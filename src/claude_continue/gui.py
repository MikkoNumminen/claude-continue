"""A tiny Tkinter toggle window for the watch loop.

One button: Start watching / Stop watching. While it's on, a status line shows
the next reset and a live countdown. The watch runs only while the app is open
(closing the window stops it) — no agent is installed.

The window is a thin shell: it runs the same ``watch.run`` loop in a background
thread, with an interruptible stop Event so Stop is instant. ``WatchController``
holds all the logic and is Tk-free (and unit-tested); ``run()`` is the view.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from . import __version__, ccusage, iterm, limits, osenv, schedule, tmux, update, watch, winterm
from . import config as config_mod
from .action import ActionError
from .config import CONFIG_PATH, resolve
from .lock import AlreadyRunning

_MAX_SESSIONS_SHOWN = 8
# Poll iTerm faster while watching (status matters then), slower when idle to
# avoid spawning osascript every few seconds for the whole time the app is open.
_SESSION_POLL_WATCHING_MS = 5000
_SESSION_POLL_IDLE_MS = 15000
# Re-check for updates periodically (the app may stay open for days) and when the
# window regains focus, so the button turns green on its own when a release drops
# — debounced so focus storms / dialog closes don't hammer the releases API.
_UPDATE_RECHECK_MS = 6 * 60 * 60 * 1000  # every 6 hours
_UPDATE_MIN_AUTO_S = 120.0               # min seconds between auto re-checks


def _default_gui_log_path():
    """Where the GUI persists watch output — next to the JSON config, so a failed
    overnight run leaves a trail the user (or the doctor) can read afterward."""
    return CONFIG_PATH.parent / "gui.log"


class _FireTap(logging.Handler):
    """Forwards each watch log record to a callback (to count fires AND surface
    warnings — passes the record, not just the message, so the callback can see
    the level)."""

    def __init__(self, callback):
        super().__init__()
        self._callback = callback

    def emit(self, record):
        try:
            self._callback(record)
        except Exception:  # noqa: BLE001 - a logging tap must never raise
            pass


class WatchController:
    """Start/stop the watch loop in a background thread. Tk-free, testable."""

    def __init__(self, runner=watch.run, log_path=None):
        self._runner = runner
        self._stop = threading.Event()
        self._stop_requested = False
        self._thread = None
        self._lock = threading.Lock()
        self._error = None
        self._fires = 0
        self._last_fired = None
        self._last_warning = None  # (datetime, message) of the latest watch warning
        self._next_fire = None  # tz-aware UTC instant the loop is armed for, or None
        # The correction the loop settled a typed time into (watch.run's fire_clock),
        # or None: the window takes it over, so it shows and keeps what the loop uses.
        self._settled_offset = None
        # The last fire the loop armed for the user's typed time (its "armed" record
        # says so): labelled theirs, though the time itself is used up before it.
        self._typed_fire = None
        # A per-instance Logger (not via getLogger) so multiple controllers don't
        # share handlers. propagate=False keeps watch logs out of the root logger.
        self._logger = logging.Logger("claude_continue.gui")
        self._logger.setLevel(logging.INFO)
        self._logger.propagate = False
        self._logger.addHandler(_FireTap(self._on_log))
        # Persist watch output to a file so a failed overnight run leaves a trail.
        # The GUI watch otherwise logs nowhere (unlike the launchd/Task-Scheduler
        # agent, whose stdout is captured). Off by default so tests stay
        # side-effect-free; the real GUI passes _default_gui_log_path().
        self._log_path = log_path
        if log_path is not None:
            self._add_file_handler(log_path)

    def _add_file_handler(self, log_path) -> None:
        try:
            from logging.handlers import RotatingFileHandler
            from pathlib import Path
            path = Path(log_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                str(path), maxBytes=512 * 1024, backupCount=2, encoding="utf-8")
            handler.setFormatter(logging.Formatter(
                "%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
            self._logger.addHandler(handler)
        except OSError:
            pass  # logging to a file is best-effort; never block watching

    # --- state queries ---
    def is_watching(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def is_stopping(self) -> bool:
        # stop was requested but the worker is still finishing an in-flight cycle
        # (an osascript/ccusage subprocess can't be interrupted by the Event)
        return self._stop_requested and self.is_watching()

    @property
    def error(self):
        return self._error

    @property
    def fires(self) -> int:
        return self._fires

    @property
    def last_fired(self):
        return self._last_fired

    @property
    def last_warning(self):
        """(datetime, message) of the most recent watch WARNING, or None. Cleared
        when a real fire lands. The UI shows it so a silently-failing watch (e.g.
        keystroke can't find its target window) doesn't just sit on 'WATCHING'."""
        return self._last_warning

    @property
    def next_fire(self):
        """The instant the running loop is armed to fire at (tz-aware UTC), or None
        while it is polling, between plans, or not running. Read from the loop's
        own "armed" record, so it includes the buffer, a retry at the uncorrected
        reset and a re-arm on the sessions' stated reset — none of which the
        estimate-plus-offset arithmetic the window used to do could know."""
        return self._next_fire if self.is_watching() else None

    def take_settled_offset(self):
        """The correction the loop settled a typed time into since last asked, or
        None. Read once: the window then owns it."""
        with self._lock:
            settled, self._settled_offset = self._settled_offset, None
        return settled

    def typed_fire(self):
        """The last fire the loop armed for a typed time, or None."""
        with self._lock:
            return self._typed_fire

    # --- control ---
    def start(self, cfg, fire_clock=None, fire_at=None, not_before=None) -> None:
        with self._lock:
            if self.is_watching():
                return
            self._stop.clear()
            self._stop_requested = False
            self._error = None
            self._last_warning = None  # a previous run's; this one has none yet
            self._next_fire = None
            self._settled_offset = None
            self._typed_fire = None
            thread = threading.Thread(target=self._run,
                                      args=(cfg, fire_clock, fire_at, not_before),
                                      daemon=True)
            self._thread = thread
            thread.start()

    def request_stop(self) -> None:
        """Ask the watch to stop and return immediately. The worker is a daemon
        thread and exits at its next sleep/loop boundary — call this from the UI
        thread so the window never blocks on an in-flight fire."""
        self._stop_requested = True
        self._stop.set()

    def stop(self, timeout=5.0) -> None:
        """Request stop and wait up to ``timeout`` for the thread to exit. For
        use OFF the UI thread (tests, CLI); the GUI uses request_stop()."""
        self.request_stop()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def close_log(self) -> None:
        """Close the log file and stop writing to it. Remove calls this before it
        deletes the settings folder the log lives in: on Windows a file held open
        can't be deleted, and the folder stayed."""
        for handler in list(self._logger.handlers):
            if isinstance(handler, logging.FileHandler):
                self._logger.removeHandler(handler)
                handler.close()

    def reopen_log(self) -> None:
        """Write to the log file again after close_log, when Remove failed and the
        window stays open."""
        import os
        # (not into a settings folder Remove deleted: that would make it again)
        if self._log_path is not None and os.path.isdir(os.path.dirname(str(self._log_path))) and not any(
                isinstance(h, logging.FileHandler) for h in self._logger.handlers):
            self._add_file_handler(self._log_path)

    def record(self, message: str) -> None:
        """Write ``message`` to the GUI log without it counting as a watch event."""
        self._logger.info("%s", message)

    # --- internals ---
    def _run(self, cfg, fire_clock=None, fire_at=None, not_before=None) -> None:
        try:
            # stop=Event.is_set + sleep=Event.wait => Stop interrupts the sleep at once
            extra: dict = {} if fire_clock is None else {"fire_clock": fire_clock,
                                                         "fire_at": fire_at}
            if not_before is not None:
                extra["not_before"] = not_before
            self._runner(
                cfg,
                logger=self._logger,
                stop=self._stop.is_set,
                sleep=self._stop.wait,
                use_lock=True,
                **extra,
            )
        except AlreadyRunning as e:
            self._error = str(e)
        except ActionError as e:
            self._error = str(e)
        except Exception as e:  # noqa: BLE001 - surface in the UI, never crash the app
            self._error = "watch stopped: %s" % e
            # The window shows this shortened; the log keeps all of it.
            self._logger.error("%s", self._error)

    def _on_log(self, record) -> None:
        message = record.getMessage()
        settled = getattr(record, "cc_settled_offset", None)
        if settled is not None:
            with self._lock:
                self._settled_offset = settled
        armed = getattr(record, "cc_fire_at", None)
        if armed is not None:
            self._next_fire = armed
            if getattr(record, "cc_typed_fire", False):
                with self._lock:
                    self._typed_fire = armed
        elif message.startswith(("fired ->", "re-fired ->")) or "polling in" in message:
            self._next_fire = None  # that target is spent, or there is none right now
        if message.startswith("fired ->"):
            with self._lock:
                self._fires += 1
                self._last_fired = datetime.now()
                self._last_warning = None  # a real fire clears a prior failure note
        elif record.levelno >= logging.WARNING:
            # "fire failed", "gave up after N retries", "ccusage unavailable",
            # timing clamps — the signals that explain a watch that looks alive but
            # isn't resuming anything. watch._fire catches the keystroke
            # ActionError and logs it here; without this it went nowhere and the
            # failure was invisible.
            with self._lock:
                self._last_warning = (datetime.now(), message)


def format_sessions(sessions, note, *, watching, cfg) -> str:
    """Render the 'Claude instances' panel shown above the button.

    ``sessions`` is a list of (name, status) where status is "working" or "idle",
    or None when unavailable. When watching, each row is annotated with whether
    the watcher will affect it — mirroring the broadcast's skip-busy logic
    (idle sessions get a `continue`; busy ones are skipped).
    """
    if sessions is None:
        return "Claude instances: " + (note or "checking…")
    if not sessions:
        return "Claude instances: none found"

    exec_mode = bool(cfg.exec_cmd)
    effective_skip_busy = cfg.skip_busy and not cfg.force
    lines = ["Claude instances (%d):" % len(sessions)]
    for name, status in sessions[:_MAX_SESSIONS_SHOWN]:
        marker = "●" if status == "working" else "○"
        if watching:
            if exec_mode:
                affect = "(headless run)"
            elif (not effective_skip_busy) or status != "working":
                affect = "-> will resume"
            else:
                affect = "-- skipped (busy)"
            lines.append("  %s %-7s %-17s %s" % (marker, status, affect, name))
        else:
            lines.append("  %s %-7s %s" % (marker, status, name))
    if len(sessions) > _MAX_SESSIONS_SHOWN:
        lines.append("  ...and %d more" % (len(sessions) - _MAX_SESSIONS_SHOWN))
    return "\n".join(lines)


def effective_cfg(cfg):
    """The config the GUI actually runs with. Pure/testable.

    On Windows/WSL, when no resume action is configured, default to keystroke so
    "Continue terminals" works out of the box — the GUI is the zero-config entry
    point, the same way the Mac app's button just broadcasts to iTerm2. (The CLI
    keeps keystroke opt-in: a focus-stealing SendKeys is fine when a user clicks a
    button, but not as a silent default for an unattended `fire`/`watch`.)
    """
    if cfg.exec_cmd or cfg.tmux or cfg.keystroke or cfg.keystroke_all:
        return cfg  # an action is already configured — don't override it
    # Native Windows: continue EVERY running Claude session (the panel lists them)
    # by writing into each one's console input — the honest match for the macOS
    # broadcast, which resumes all sessions, not one window.
    if osenv.is_windows():
        return replace(cfg, keystroke=True, keystroke_all=True)
    # WSL: Claude runs as a Linux process Win32_Process can't enumerate, so the
    # tab-cycling can't see it — fall back to the single titled-window keystroke.
    if osenv.detect() == osenv.WSL:
        return replace(cfg, keystroke=True)
    return cfg


def win_instances_mode(cfg) -> bool:
    """True when the panel should list running Claude Code processes rather than
    iTerm2/tmux sessions. Scoped to native Windows: WSL's Claude runs as a Linux
    process that Win32_Process can't see, and macOS/Linux use the other paths."""
    return osenv.is_windows() and not cfg.tmux


def instance_mark(state, *, now, watching, gated) -> str:
    """The status column for one instance row. Pure.

    With the limit gate on, "-> will continue" is a promise only for a session the
    transcript shows parked on a spent limit. Saying it for every row was the old
    behaviour, and it was a lie the action then had to break — the panel claiming
    five sessions would resume while the gate quietly resumed none is exactly the
    kind of gap that makes a silent watcher impossible to debug.
    """
    if not gated:
        return "-> will continue" if watching else ""
    if state is None or not state.known:
        return "state unknown"
    if state.kind == "fresh":
        # cleared with /clear, or newly started: no paused work in it to resume
        return "cleared/new"
    if state.capped and not state.stale(now):
        # A model cap is never the watcher's to act on: `continue` cannot buy credits
        # or switch models, so nothing happens for this row when its reset lands, then
        # or ever. The "waits for HH:MM" branch below is kind-blind (LimitState.waiting
        # is true for any limited state with a future reset), so it used to render this
        # row WORD FOR WORD like a session the watch really does resume, leaving
        # nothing but the colour to tell them apart — and colour alone is not a thing
        # to hang it on. The reset is still worth showing, since it says when the model
        # comes back; it just must not read as a place in the queue. Through the
        # `capped` property so this and instance_tone read the SAME condition: a local
        # `kind == "model"` test here dropped the limited/known guards the tone keeps,
        # which is another way back to identical text in two different colours.
        if state.waiting(now):
            return "model cap %s" % state.reset_at.astimezone().strftime("%H:%M")
        return "model limit"
    if state.resumable(now):
        return "-> will continue" if watching else "limit spent"
    if state.waiting(now) and state.reset_at is not None:
        return "waits for %s" % state.reset_at.astimezone().strftime("%H:%M")
    if state.limited and state.stale(now):
        return "old limit"
    if state.limited:
        # No state reaches here today — every limited one is absorbed above. It stays
        # as the landing spot for a limit kind that doesn't exist yet, so a new one
        # can't fall through to "not limited", which would be the worst answer of all.
        return "%s limit" % (state.kind or "unknown")
    return "not limited"


ROW_LIMITED = "limited"   # parked on a spent limit, nothing watching yet
ROW_COVERED = "covered"   # same session, with a watch running that will resume it


def instance_tone(state, *, now, watching, gated):
    """Which colour an instances row is painted: ``ROW_LIMITED``, ``ROW_COVERED``,
    or None for the plain body colour. Pure.

    A session Claude cut off is the one row in the panel that means something is
    stopped, and among otherwise identical mono rows it read exactly like a session
    that is merely idle. It is painted amber while nothing is watching, and green
    once a watch is running that will actually resume it — the same rows moving from
    "needs attention" to "handled", which is the whole point of pressing the button.

    A model cap stays amber even while watching: ``continue`` cannot buy credits or
    switch models, so that session is NOT taken care of and must not be painted as
    if it were. A limit too old to act on (``stale``) gets no colour at all — that is
    an abandoned session rather than a paused one, and the watcher leaves it alone.

    Only the gated mode reads limit state, so only it can colour rows; with the gate
    off the panel makes no limit claim about any row and none is coloured."""
    if not gated or state is None or not state.known:
        return None
    if not state.limited or state.stale(now):
        return None
    if state.kind == "model":
        return ROW_LIMITED
    return ROW_COVERED if watching else ROW_LIMITED


def instance_rows(instances, note, *, watching=False, skip_dirs=(),
                  states=None, now=None):
    """The instances panel as ``(text, tone)`` rows — the colour-carrying form of
    ``format_instances`` (which is this, joined). Pure.

    Split out because a Tk label can only paint one colour: the panel needs a widget
    per row for the limited sessions to stand out, and the row/colour decision has to
    stay testable without a display. ``tone`` is a ``ROW_*`` constant or None; see
    ``instance_tone`` for what the colours mean and ``format_instances`` for the row
    text itself."""
    if instances is None:
        return [("Claude instances: " + (note or "checking…"), None)]
    if not instances:
        return [("Claude instances: none running", None)]
    now = now or datetime.now(timezone.utc)
    gated = states is not None
    rows = [("Claude instances (%d):" % len(instances), None)]
    for inst in instances[:_MAX_SESSIONS_SHOWN]:
        name, pid = inst[0], inst[1]
        cwd = inst[2] if len(inst) > 2 else ""
        # native install lists as "claude"; an npm node CLI lists as "claude (node)"
        # so it still reads as a Claude instance, not a stray node process.
        label = name if name == "claude" else "claude (%s)" % name
        folder = winterm.dir_label(cwd)
        if folder:
            label = "%s · %s" % (label, folder)
        if len(label) > 24:  # cap the WHOLE label — "claude (node) · <folder>" rows
            label = label[:23] + "…"  # too, so no row outgrows the card's wraplength
        if winterm.dir_skipped(cwd, skip_dirs):
            rows.append(("  ○ %-24s %-16s (pid %s)" % (label, "skipped", pid), None))
            continue
        state = (states or {}).get(cwd)
        mark = instance_mark(state, now=now, watching=watching, gated=gated)
        tone = instance_tone(state, now=now, watching=watching, gated=gated)
        if mark:
            rows.append(("  ● %-24s %-16s (pid %s)" % (label, mark, pid), tone))
        else:
            rows.append(("  ● %-24s (pid %s)" % (label, pid), tone))
    if len(instances) > _MAX_SESSIONS_SHOWN:
        rows.append(("  ...and %d more" % (len(instances) - _MAX_SESSIONS_SHOWN), None))
    return rows


def format_instances(instances, note, *, watching=False, skip_dirs=(),
                     states=None, now=None) -> str:
    """Render the Windows 'Claude instances' panel — the running Claude Code
    terminal sessions (``claude.exe`` / node CLI; helper processes like Chrome's
    native host are already classified away by the lister). Windows has no
    iTerm2-style "is processing" signal, so there's no working/idle marker; each
    is shown as running. ``instances`` is a list of ``winterm.Instance`` (legacy
    (name, pid) tuples accepted), or None when unavailable. Each row names the
    session's working folder when known ("claude · HRManager") so the user can
    tell WHICH terminal a row is — the fix for rows being indistinguishable and
    getting mis-attributed to the wrong terminal.

    While watching (continue-all mode), each row is annotated "-> will continue"
    so the panel and the action agree — the panel showing N instances now means
    all N get a `continue` at reset, closing the gap that made it look like the
    watcher ignored them. A row matching ``skip_dirs`` is annotated "skipped"
    instead (always, not just while watching — it's standing config), rendered
    from the SAME ``winterm.dir_skipped`` match the action uses, so what the
    panel claims and what continue-all does can't drift apart.

    ``states`` maps a working directory to its ``limits.LimitState``; when given,
    each row reports what the limit gate will actually do with it (see
    ``instance_mark``) rather than promising a resume the gate would decline.

    The plain-text form: the same rows ``instance_rows`` builds, minus the colour."""
    return "\n".join(text for text, _ in instance_rows(
        instances, note, watching=watching, skip_dirs=skip_dirs, states=states, now=now))


LIMIT_MODE_LABEL = "Only continue sessions that hit the limit"


def limit_mode_hint(require_limit: bool, text: str = "continue",
                    save_failed: bool = False, in_help: bool = False,
                    exec_cmd=None) -> str:
    """Plain-language consequence of the limit-mode switch. Pure.

    Both modes are legitimate, so neither is described as the wrong one. What the
    hint must make unmissable is which sessions get typed into, because that is the
    whole difference and it is invisible until a reset lands hours later.

    ``save_failed`` is carried HERE rather than in the shared note line because
    ``refresh`` rewrites that line every second — a warning put there would flash
    for under a second and be gone before it could be read.
    """
    text = short_message(text, _MAX_PROMPT_CHARS)  # a whole prompt is a valid setting
    if exec_cmd:  # exec runs before any gate (action.perform)
        hint = ("changes nothing that is sent: your settings run a command at each "
                "reset, and again if no new usage window shows.")
    elif require_limit:
        hint = ("“%s” goes out only while a session Claude has cut off is waiting; "
                "which sessions get it depends on the mode%s."
                % (text, "" if in_help else " (How it works)"))
    else:
        hint = ("every running Claude session gets “%s” at each reset, whether it hit "
                "the limit or not." % text)
    if save_failed:
        hint += "  (couldn’t be saved — applies to this session only)"
    return hint


def limit_mode_enabled(*, watching: bool) -> bool:
    """Whether the limit-mode switch is usable right now. Pure.

    Locked only while a watch runs, because settings apply at start — the same rule
    as "Fire at". Deliberately NOT also gated on quota mode: ``watch_mode["quota"]``
    is set when a watch starts and never cleared when it stops, so keying off it
    left the switch permanently dead after the first quota run. While idle both
    buttons are available, so the setting is live either way.
    """
    return not watching


def update_decision(info, *, frozen):
    """Pure decision for the 'checked' phase. Returns (kind, message) where kind
    is 'prompt' (offer to download+restart) or 'none' (just show the message).
    Kept side-effect-free so it's unit-testable without Tk."""
    if info is None or info.error:
        return "none", "update check failed: %s" % (info.error if info else "no data")
    if not info.newer:
        return "none", "up to date (v%s)" % info.current
    # info.latest is the tag (already "vX.Y.Z"); info.current is bare (e.g. "0.3.0").
    if not frozen:
        return "none", "%s available: run git pull" % info.latest
    if not info.asset_url:
        return "none", "%s: no build for this system" % info.latest
    return "prompt", "%s available" % info.latest


_BTN_UPDATE_AVAILABLE = "#1a7f37"  # green: an installable update is waiting
_BTN_UP_TO_DATE = "#736d65"        # the muted text grey: current / nothing to install
# (readable as TEXT colour — we tint the button's text + the status line, never
# the button background: a coloured highlightbackground paints an ugly box on the
# macOS native button.)


def should_auto_recheck(last_check, now, *, min_interval=_UPDATE_MIN_AUTO_S):
    """Debounce automatic update re-checks: True only if enough time has passed
    since the last one (so a focus storm or a closing dialog can't hammer the
    releases API). ``last_check`` is None before the first check. Pure/testable."""
    if last_check is None:
        return True
    return (now - last_check) >= min_interval


_NOTE_WARN = "#a00"
_NOTE_OK = "#2a7d38"  # the covered-row green: 4.6:1 on the window


# --- visual theme -----------------------------------------------------------
# A calm, light palette with ONE warm accent (terracotta) used only for the
# primary action. Every text colour clears 4.5:1 on what it is drawn on
# (TestTextContrast); focus is a dark ring, not the accent. The status dot carries semantic colour
# (grey idle / green watching / amber stopping / red error); everything else is
# neutral text on a near-white surface. Driven entirely through a restyled
# ``clam`` ttk theme so the same drawn look renders on macOS, Windows and Linux
# (the native aqua/win themes ignore widget colours — clam doesn't).
_PALETTE = {
    "bg": "#f3f2ef",        # warm near-white window background
    "surface": "#ffffff",   # raised card (instances panel)
    "border": "#e3e0da",    # hairline border / field outline
    "text": "#23201d",      # near-black, slightly warm body text
    "muted": "#736d65",     # secondary text (detail, explanation)
    "accent": "#b2531d",    # warm terracotta — the single accent
    "accent_hi": "#974618",  # accent pressed/hover
    "accent_fg": "#ffffff",  # text on the accent button
    "sec_text": "#3a352f",  # secondary-button label
    "sec_hi": "#f0eee9",    # secondary/update button hover fill
    "field": "#ffffff",     # entry field background
    "idle": "#bdb8b0",      # dot: idle
    "watching": "#2f8a3e",  # dot: watching
    # instances panel row tints (see instance_tone). Amber = stopped on a limit and
    # nothing is watching; green = the same row with a watch that will resume it —
    # the watching dot's green, a shade darker because this one is small mono TEXT
    # on the white card and the lighter dot colour lands under 4.5:1 there. Both clear
    # WCAG AA against the card (5.1:1); test_gui pins that, so a later "nicer" shade
    # can't quietly drop back under it.
    "row_limited": "#a05f00",
    "row_covered": "#2a7d38",
    "stopping": "#cf8a1c",  # dot: stopping
    "error": "#c0392b",     # dot: stopped on error
    "disabled_bg": "#dcd9d3",
    "disabled_fg": "#a59f96",
}
# Baseline window size, and the floor the user can shrink it to. The window opens at
# the larger of the baseline and what its content needs (see fitted_geometry).
_BASE_SIZE = (500, 0)  # height: whatever the content needs
_MIN_SIZE = (450, 420)
_PADDING = (24, 20, 24, 16)  # around the content: left, top, right, bottom
# Kept clear at the top and at the bottom of the screen where its real work area is
# unknown (everywhere but Windows): room for a menu bar, panel or dock.
_SCREEN_MARGIN_PX = 40
# Estimate of what borders and title bar add (w, h), until the window can be measured.
_HIDDEN_CHROME = (16, 48)
# Longest error/warning shown in the window. Some carry a subprocess's whole stderr,
# which wrapped would take the space the buttons need.
_MAX_MESSAGE_CHARS = 240
# Longest text put in a dialog, and the mark left where its middle was cut out.
_MAX_DIALOG_CHARS = 700
_MAX_DIALOG_LINES = 12
_DIALOG_CUT = " […] "
# Longest excerpt of the configured continue text quoted under the limit switch.
_MAX_PROMPT_CHARS = 60
_DOT_PX = 12  # diameter of the status indicator canvas dot

# Preferred UI / monospace families, best-first. The first one actually installed
# wins; if none are present we fall back to Tk's own default family, so the app
# never depends on a specific font being available (cross-platform requirement).
_UI_FONT_STACK = ("Segoe UI", "SF Pro Text", "Helvetica Neue", "Inter",
                  "Roboto", "Cantarell", "DejaVu Sans", "Arial")
_MONO_FONT_STACK = ("Cascadia Mono", "Cascadia Code", "SF Mono", "Menlo",
                    "Consolas", "Roboto Mono", "DejaVu Sans Mono", "Courier New")


def _pick_family(available, preferred, fallback):
    """First family in ``preferred`` that's installed (``available`` is the set of
    family names from ``tkfont.families()``), else ``fallback``. Pure, so the
    graceful-fallback logic is unit-testable without a display."""
    for family in preferred:
        if family in available:
            return family
    return fallback


def _build_fonts(root):  # pragma: no cover - needs a display; logic is in _pick_family
    """Named ``tkfont.Font`` objects for the type hierarchy, bound to ``root``.
    Families come from the stacks above with a fall-back to Tk's defaults."""
    from tkinter import font as tkfont
    available = set(tkfont.families(root))
    ui = _pick_family(available, _UI_FONT_STACK, tkfont.nametofont("TkDefaultFont").cget("family"))
    mono = _pick_family(available, _MONO_FONT_STACK, tkfont.nametofont("TkFixedFont").cget("family"))
    return {
        "time": tkfont.Font(root=root, family=ui, size=28, weight="bold"),
    "left": tkfont.Font(root=root, family=ui, size=13),
    "caption": tkfont.Font(root=root, family=ui, size=9, weight="bold"),
    "status": tkfont.Font(root=root, family=ui, size=10, weight="bold"),
        "body": tkfont.Font(root=root, family=ui, size=10),
        "small": tkfont.Font(root=root, family=ui, size=9),
        "button": tkfont.Font(root=root, family=ui, size=10, weight="bold"),
        "mono": tkfont.Font(root=root, family=mono, size=10),
    }


def _build_style(root, fonts, p):  # pragma: no cover - needs a display
    """Restyle the ``clam`` ttk theme into the palette above. Falls back silently
    to whatever theme is active if ``clam`` is unavailable (it ships with Tk, so
    that's only a defensive guard)."""
    import tkinter as tk
    from tkinter import ttk
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass
    style.configure(".", background=p["bg"], foreground=p["text"], font=fonts["body"])
    # frames
    style.configure("App.TFrame", background=p["bg"])
    style.configure("Card.TFrame", background=p["surface"], bordercolor=p["border"],
                    relief="solid", borderwidth=1)
    # labels — the type hierarchy
    style.configure("TLabel", background=p["bg"], foreground=p["text"], font=fonts["body"])
    style.configure("Body.TLabel", background=p["bg"], foreground=p["text"], font=fonts["body"])
    style.configure("Status.TLabel", background=p["bg"], foreground=p["text"], font=fonts["status"])
    style.configure("Detail.TLabel", background=p["bg"], foreground=p["muted"], font=fonts["body"])
    style.configure("Hint.TLabel", background=p["bg"], foreground=p["muted"], font=fonts["body"])
    style.configure("Caption.TLabel", background=p["bg"], foreground=p["muted"],
                    font=fonts["caption"])
    style.configure("Left.TLabel", background=p["bg"], foreground=p["text"], font=fonts["left"])
    style.configure("Tip.TLabel", background=p["surface"], foreground=p["text"],
                    font=fonts["body"])
    style.configure("Note.TLabel", background=p["bg"], foreground=p["muted"], font=fonts["body"])
    style.configure("Mono.TLabel", background=p["surface"], foreground=p["text"], font=fonts["mono"])
    # checkbutton — the limit-mode switch. Explicit background/foreground because a
    # bare ttk.Checkbutton keeps the OS default panel colour and reads as a foreign
    # element dropped on the app's surface.
    style.configure("Body.TCheckbutton", background=p["bg"], foreground=p["text"],
                    font=fonts["body"], focuscolor=p["text"], focusthickness=1)
    style.map("Body.TCheckbutton",
              background=[("active", p["bg"])],
              foreground=[("disabled", p["disabled_fg"])])
    # entry — flat field with an accent focus ring
    style.configure("TEntry", fieldbackground=p["field"], foreground=p["text"],
                    bordercolor=p["border"], lightcolor=p["border"], darkcolor=p["border"],
                    insertcolor=p["text"], relief="flat", padding=4)
    style.map("TEntry",
              bordercolor=[("focus", p["text"]), ("disabled", p["border"])],
              lightcolor=[("focus", p["text"])], darkcolor=[("focus", p["text"])],
              fieldbackground=[("disabled", p["bg"])],
              foreground=[("disabled", p["disabled_fg"])])
    # the fire time: the largest thing in the window. While a watch runs the field
    # is locked but its time is the one that matters, so it stays in full text colour.
    style.configure("Time.TEntry", padding=(6, 0))
    style.map("Time.TEntry",
              bordercolor=[("focus", p["text"]), ("disabled", p["bg"])],
              lightcolor=[("focus", p["text"]), ("disabled", p["bg"])],
              darkcolor=[("focus", p["text"]), ("disabled", p["bg"])],
              fieldbackground=[("disabled", p["bg"])],
              foreground=[("disabled", p["text"])])
    # primary action — the one filled accent button
    style.configure("Primary.TButton", background=p["accent"], foreground=p["accent_fg"],
                    font=fonts["button"], borderwidth=0, focuscolor=p["accent_fg"],
                    focusthickness=1, relief="flat", padding=(16, 9))
    style.map("Primary.TButton",
              background=[("disabled", p["disabled_bg"]), ("pressed", p["accent_hi"]),
                          ("active", p["accent_hi"])],
              foreground=[("disabled", p["disabled_fg"])])
    # secondary action — outlined, quieter than primary
    style.configure("Secondary.TButton", background=p["bg"], foreground=p["sec_text"],
                    font=fonts["body"], bordercolor=p["border"], lightcolor=p["border"],
                    darkcolor=p["border"], borderwidth=1, focuscolor=p["text"],
                    focusthickness=1, relief="solid", padding=(16, 7))
    style.map("Secondary.TButton",
              background=[("disabled", p["bg"]), ("pressed", p["sec_hi"]), ("active", p["sec_hi"])],
              foreground=[("disabled", p["disabled_fg"])])
    # update button — small outlined control; colour variants carry the signal
    style.configure("Update.TButton", background=p["bg"], foreground=p["muted"],
                    font=fonts["small"], bordercolor=p["border"], lightcolor=p["border"],
                    darkcolor=p["border"], borderwidth=1, focuscolor=p["text"],
                    focusthickness=1, relief="solid", padding=(10, 5))
    style.map("Update.TButton",
              # white, not sec_hi: the muted and green labels fall under 4.5:1 on that
              background=[("active", p["surface"]), ("disabled", p["bg"])],
              foreground=[("disabled", p["disabled_fg"])])
    # foreground-only variants (inherit Update.TButton's box) for the up-to-date /
    # update-available signal — green when installable, grey when current.
    style.configure("Pos.Update.TButton", foreground=_BTN_UPDATE_AVAILABLE)
    style.configure("Muted.Update.TButton", foreground=_BTN_UP_TO_DATE)
    # link — flat, borderless, muted (How it works / Use estimate / Remove app…);
    # quiet, so the accent stays on the one primary action
    style.configure("Link.TButton", background=p["bg"], foreground=p["muted"],
                    font=fonts["body"], borderwidth=0, focuscolor=p["text"],
                    focusthickness=1, relief="flat", padding=(1, 2))
    style.map("Link.TButton",
              background=[("active", p["bg"]), ("pressed", p["bg"])],
              foreground=[("active", p["text"]), ("disabled", p["disabled_fg"])])
    return style


def watching_note(last_warning, last_fired, fires):
    """The status note shown while watching, as (text, color). The latest warning
    wins over the 'last fired' confirmation when it's at least as recent — a failed
    fire isn't fatal (the loop keeps retrying), but the user must SEE it, else
    "WATCHING" looks fine while nothing is resuming. ('', None) when there's nothing
    to show. Pure so the precedence is testable (it used to live inline in run())."""
    if last_warning is not None and (last_fired is None or last_warning[0] >= last_fired):
        return ("⚠ %s" % last_warning[1], _NOTE_WARN)
    if last_fired is not None:
        return ("last fired %s ✓  (%d total)" % (last_fired.strftime("%H:%M"), fires), _NOTE_OK)
    return ("", None)


def should_annotate_continue(watching, quota, keystroke_all):
    """Whether the Windows instances panel should mark each row '-> will continue':
    only while actively continuing every session (continue-all), never in quota
    mode (which just opens a window and doesn't touch the listed PIDs). Pure."""
    return bool(watching and not quota and keystroke_all)


# Moved to schedule (the watch loop needs it too); the name stays here for callers.
offset_from_clock = schedule.offset_from_clock


def format_countdown(seconds: int) -> str:
    """How long is left, as a phrase that can follow a clock time: ``in 4h 27m``,
    ``in 27m``, ``in under a minute``, or ``due now``.

    The hour is dropped under an hour ("in 27m", not "in 0h 27m") so the short waits
    that matter most read at a glance. Minutes are zero-padded only in the hour form —
    there they read as a clock component, and "in 4h 5m" looks like a broken clock,
    while a bare minute count has nothing to line up with ("in 9m").

    ``due now`` covers a fire time that has already passed: the ccusage estimate
    regularly sits a few minutes early, and the window it describes hasn't rolled over
    yet, so the honest reading is "any moment", not a negative or a frozen "0h 00m".
    Truncates rather than rounds, like any countdown (4h 27m 59s is still 4h 27m).
    Pure and testable."""
    if seconds <= 0:
        return DUE_NOW
    if seconds < 60:
        return "in under a minute"
    hours, mins = divmod(seconds // 60, 60)
    if hours:
        return "in %dh %02dm" % (hours, mins)
    return "in %dm" % mins


def _next_local(clock, now: datetime) -> datetime:
    """The next local instant showing ``clock`` (hour, minute) after ``now``, right
    across a change of the clocks (a replace() on a fixed offset was an hour off)."""
    return schedule.next_clock(now, *clock)


# The fire time's one-line hints. Short on purpose: the window shows at most 25
# words of helper text (see HELPER_LINES), and the rest is in tooltips and in
# "How it works".
HINT_ESTIMATE = "Estimated from your usage"
HINT_SET = "Set by you"
HINT_CHECKING = "Checking your usage…"
HINT_UNKNOWN = "Can't read your usage yet"
HINT_NO_WINDOW = "No usage window yet"
HINT_NEXT_WINDOW = "At your next window"
HINT_OPENING = "Opening a window now"
HINT_BAD_TIME = "Enter a time like 17:42"
HINT_PAST_TIME = "That time has passed"
# The update line and the session list's heading count towards the 25 words too.
UPDATE_LINE_READY = "%s available — click ⟳ to update"
UPDATE_LINE_WAITS = "%s: stop watching to update"  # DECISION U3


def update_line(msg: str, watching: bool) -> str:
    """The update status line, as the watch now is: an update found while not
    watching said "click ⟳ to update" through a Start, and "stop watching" stayed
    after Stop. Any other line is as it was. Pure."""
    for line in (UPDATE_LINE_READY, UPDATE_LINE_WAITS):
        head, tail = line.split("%s")
        if msg.startswith(head) and msg.endswith(tail) and len(msg) > len(head + tail):
            version = msg[len(head):len(msg) - len(tail)]
            return (UPDATE_LINE_WAITS if watching else UPDATE_LINE_READY) % version
    return msg
SESSIONS_NOT_LISTED = "not shown here"
HINT_FAR_TIME = "Over 5 hours from the estimate"
_MAX_CORRECTION_S = 5 * 3600
NOTE_IDLE = "Sends nothing until then."
NOTE_NOW = "The time shown has passed."  # the button doesn't wait for it
DUE_NOW = "due now"
LIMIT_NOT_SAVED = "Not saved"  # under the switch when saving fails
# Every hint the fire time can show, and the note under the action: one of each is
# on screen at a time, and the budget test adds the longest of each.
HELPER_LINES = (HINT_ESTIMATE, HINT_SET, HINT_CHECKING, HINT_UNKNOWN, HINT_NO_WINDOW,
                HINT_NEXT_WINDOW, HINT_OPENING, HINT_BAD_TIME, HINT_FAR_TIME,
                HINT_PAST_TIME)


def fire_view(raw_reset, offset_seconds: int, *, watching: bool = False,
              quota: bool = False, now: datetime | None = None, clock=None,
              source: str = "none", armed: datetime | None = None,
              clock_at: datetime | None = None, typed_armed: datetime | None = None):
    """The fire time block as ``(time, left, hint)``: the HH:MM in the big field,
    the time left beside it ("in 2h 09m", or ""), and one short line under it. Pure.

    ``time`` is when the watch fires: the ccusage estimate plus the user's
    correction, a time typed before there was an estimate (``clock``), or, while
    watching, the instant the loop is armed for (``armed``), so the field and the
    countdown agree with what will happen. The hint says where the time comes from,
    or why there is none; a correction kept with no window to apply it to is said
    so, or an emptied field after Start would read as "my time vanished"."""
    if now is None:
        now = datetime.now(timezone.utc)
    corrected = mins = None
    if watching and armed is not None:
        corrected = armed.astimezone()
    elif raw_reset is not None:
        floor = None
        if watching and clock is not None:
            # A typed time still pending: the loop settles it on this window when it
            # next looks (or, over five hours from it, continues at the later of the
            # estimate and the time typed), not on the correction from before. Shown
            # so until the loop is armed.
            settled = schedule.settle_pending(raw_reset, clock[0], clock[1], now, at=clock_at)
            offset_seconds = 0 if settled is None else settled
            if settled is None and clock_at is not None and clock_at > raw_reset:
                floor = clock_at
        # The offset goes on the UTC instant and is localised after (see
        # offset_from_clock): a local datetime would keep the pre-DST offset.
        corrected = (floor or raw_reset + timedelta(seconds=offset_seconds)).astimezone()
    elif clock is not None:
        corrected = _next_local(clock, now)
    mins = int(round(offset_seconds / 60.0))
    # (``typed_armed``: the fire the loop armed for a typed time — it says so on its
    # record — still the user's once the time itself is used up a buffer before it)
    by_user = clock is not None or mins != 0 or (
        watching and armed is not None and armed == typed_armed)
    if corrected is not None:
        shown = corrected.strftime("%H:%M")
        # No countdown where nothing is scheduled for that time: a watch that isn't
        # armed (polling, or between fires), or a typed time with no usage reading to
        # measure it against — the loop waits for one. The primary button and the
        # watch panel name a time only when there is a countdown to it.
        if watching and armed is None:
            # (usage that can't be read is said so: the loop is polling, not opening
            # or waiting for a window)
            return (shown, "", HINT_UNKNOWN if source == "unavailable"
                    else HINT_OPENING if quota else HINT_NEXT_WINDOW)
        if raw_reset is None and source in ("unavailable", "none", "checking") \
                and not (watching and armed is not None):
            return (shown, "", {"unavailable": HINT_UNKNOWN, "none": HINT_NO_WINDOW,
                                "checking": HINT_CHECKING}[source])
        left = format_countdown(int((corrected - now).total_seconds()))
        return (shown, left, HINT_SET if by_user else HINT_ESTIMATE)
    kept = (" · %+d min kept" % mins) if mins else ""
    if watching:
        if source == "unavailable":
            return ("", "", HINT_UNKNOWN + kept)
        return ("", "", (HINT_OPENING if quota else HINT_NEXT_WINDOW) + kept)
    if source == "checking":
        return ("", "", HINT_CHECKING)
    if source == "unavailable":
        return ("", "", HINT_UNKNOWN)
    return ("", "", HINT_NO_WINDOW + kept)


def due_in_force(left: str, *, bad: bool, in_force: bool = True) -> bool:
    """Whether the main button has nothing to wait for: the time shown has passed,
    it is the correction in force, and the field holds no error. A passed time not
    in force is Start's to judge (``refusal_on_tick``); in the second before its
    minute it still waits. Pure."""
    return left == DUE_NOW and not bad and in_force


def refusal_on_tick(raw_reset, shown: str, left: str, offset: int, entered: int,
                    now: datetime):
    """``(offset, error)``: what Start would make of the time shown, when it is a
    correction not yet in force whose moment has come, judged by
    ``reset_commit_state`` on the shown HH:MM (not the field's text, which may be
    empty or half typed) with the same ``now`` as the countdown. Its error, or the
    offset it moves to (on the night the clocks go back, the second 03:30); else
    ``(offset, None)`` unchanged. Pure."""
    if left != DUE_NOW or raw_reset is None or offset == entered or not shown:
        return (offset, None)
    new_offset, _clock, error = reset_commit_state(raw_reset, shown, offset, None,
                                                   now=now, in_force=entered)
    return (offset, error) if error is not None else (new_offset, None)


def primary_label(time_text: str, due: bool = False) -> str:
    """The primary button: what pressing it does. It starts a wait and sends
    nothing now, so it names the time it waits for; when that time has passed
    (``due``: a correction in force from before, an estimate running early), there
    is nothing left to wait for but the buffer, and it says so."""
    if due:
        return "Continue in a moment"
    if time_text:
        return "Wait until %s, then continue" % time_text
    return "Wait for the reset, then continue"


QUOTA_LABEL = "Keep a usage window open"
STOP_LABEL = "Stop watching"


def status_text(*, watching: bool, stopping: bool, error: bool) -> str:
    """The one-word state at the top of the window."""
    if error:
        return "Stopped"
    if stopping:
        return "Stopping…"
    return "Watching" if watching else "Not watching"


def watch_panel_text(*, quota: bool, time_text: str, stopping: bool) -> str:
    """What takes the primary button's place while a watch runs: the state and the
    fire time (the stop control sits beside it)."""
    if stopping:
        return "Stopping after this cycle"
    when = ("at " + time_text) if time_text else "at the next reset"
    if quota:
        return "Watching · opens a usage window %s" % when
    return "Watching · continues %s" % when


# The primary button and the watch panel's Stop share one place: a press this soon
# after it swapped is the second click of a double-click meant for the other one.
SWAP_HOLD_S = 0.5
PRESS_STALE_S = 5.0  # a mouse-down older than this was let go elsewhere


def swap_settled(swapped_at: float, now: float) -> bool:
    """Whether the action place has shown what it shows long enough to take a press
    (``SWAP_HOLD_S``). Pure."""
    return now - swapped_at >= SWAP_HOLD_S


def press_moment(pressed, now: float) -> float:
    """When a press on the main or quota button began: the mouse-down (``pressed``,
    a click acts on release, so a press begun within the swap guard and let go
    after it slipped through), else now (a key, or a mouse-down so old it was a
    press let go elsewhere). Pure."""
    if pressed is not None and 0 <= now - pressed < PRESS_STALE_S:
        return pressed
    return now


def focus_after_swap(watching: bool) -> str:
    """Where the keyboard goes when the main button and the watch panel swap:
    "stop" after Start, and after Stop the "Fire at" field, not the main button.
    A key held on Stop autorepeats, and on the main button it would start a new
    watch once the swap guard lapsed; in the field it types, or commits the time,
    and starts nothing. (A key held on Start reaching Stop only stops.) Pure."""
    return "stop" if watching else "field"


def hand_over(poll, fetch) -> None:
    """The poll thread's work: ask ``fetch`` (ccusage's active block) and hand the
    answer over in ``poll["incoming"]`` (one assignment), never writing the
    estimate itself. The UI thread applies it (apply_poll) between handlers, so no
    handler (a Start press, a commit) sees it change halfway."""
    try:
        block = fetch()
        poll["incoming"] = (block.reset_at if block else None,
                            "" if block else "no active window yet",
                            "window" if block else "none")
    except Exception:  # noqa: BLE001
        poll["incoming"] = (None, "ccusage unavailable", "unavailable")


def recommit_on_estimate(applied: bool, editing: bool, bad: bool, pending: bool) -> bool:
    """Whether a time being typed is read again against an estimate just applied, so
    the countdown and the button follow the field: a correction of the estimate. A
    pending typed time (no estimate when it was typed) is left to settle_field,
    which keeps the instant it named (a fall-back night's first 03:30). Pure."""
    return applied and editing and not bad and not pending


def start_blocked_by(fate: str):
    """What a typed time's fate at a Start press says (typed_time_fate): None to go
    on, "passed" (it was dropped: the button showed a time now gone) or "field"
    (refused: the field shows why). Either way nothing starts. Pure."""
    return {"drop": "passed", "refuse": "field"}.get(fate)


def apply_poll(poll) -> bool:
    """Apply the estimate the poll thread handed over (``poll["incoming"]``) to
    ``poll``, on the UI thread: whether there was one. The thread never writes
    ``reset_at`` itself, so it can't change under a handler. Pure."""
    incoming = poll.pop("incoming", None)
    if incoming is None:
        return False
    poll["reset_at"], poll["note"], poll["source"] = incoming
    return True


def field_follows(focused: bool, text: str, painted_text, edited: bool = False) -> bool:
    """Whether the "Fire at" field is repainted from the estimate: when the cursor
    is elsewhere, or in it with nothing edited (focus alone, as after Stop, is not
    an edit). Edited is a key that changed the text since the last paint, or a
    text other than the one painted (a paste). An edited field is left as typed,
    even when cleared back to what was painted. Pure."""
    return not focused or (not edited and text == painted_text)


def field_edited(focused: bool, text: str, painted_text, *, bad: bool,
                 edited: bool = False) -> bool:
    """Whether Start reads the field as typed rather than as painted: it is being
    edited, or shows an error (its text is the user's, and the error path says
    why it can't start; a "time changed" dialog there repeated on every press,
    since nothing is painted over an error). Pure."""
    return bad or not field_follows(focused, text, painted_text, edited)


def estimate_moved_under(edited: bool, painted, current) -> bool:
    """Whether the estimate a Start would use is not the one the field (and the
    main button's time) was last painted from: it changed in the second before the
    press. Start then repaints and asks for another press rather than run on a
    time the button didn't show. A field being edited is read as typed. Pure."""
    return not edited and painted != current


def watch_commands(controller, watch_mode, start_watch, ready=lambda: True,
                   repaint=lambda: None):
    """What the primary, quota and "Stop watching" buttons do. Stop stops a watch of
    either kind (the panel replaces the primary button while watching, so a stop that
    only the start buttons could give left the panel's Stop doing nothing). A start
    press while ``ready()`` is false (the place just swapped) does nothing; Stop is
    never held back (a double-click on Start then starts and stops, sending nothing,
    where a Stop dropped would leave a watch that sends), and repaints at once."""
    def busy():
        return controller.is_watching() or controller.is_stopping()

    def primary():
        if not ready():
            return
        if busy():
            if not watch_mode["quota"]:
                controller.request_stop()  # non-blocking
        else:
            start_watch(quota=False)

    def quota():
        if not ready():
            return
        if busy():
            if watch_mode["quota"]:
                controller.request_stop()
        else:
            start_watch(quota=True)

    def stop():
        # Never held back by ready(): a Stop dropped is a watch that still sends,
        # while a Stop that lands from a double-click on Start only stops what was
        # just started, sending nothing.
        if busy():
            controller.request_stop()
            repaint()

    return {"primary": primary, "quota": quota, "stop": stop}


def how_it_works(cfg, require_limit: bool) -> str:
    """The text behind "How it works": everything the window used to say in grey."""
    # What the main button does: terminal mode, with the switch as it is now (a
    # configured start_window is the quota button's, not this one's).
    main = replace(cfg, start_window=False, require_limit=require_limit)
    return "\n\n".join((
        watch_explanation(main),
        gate_explanation(main),
        "The time: estimated from your Claude usage. If it lands early or late, type "
        "the real time; the difference is kept for later windows. “Use estimate” "
        "drops it. The time can be changed only while not watching.",
        "Keep a usage window open: opens a fresh usage window at each reset, so your "
        "5-hour windows run back to back, and one at once if none is open. It sends a "
        "short headless request and types into no terminal.",
        timing_explanation(cfg, sessions_drive=watch._sessions_can_drive(main)),
    ))


def gate_explanation(cfg) -> str:
    """The "How it works" paragraph on the limit switch, for the main button's mode
    (``cfg``). Pure."""
    if cfg.exec_cmd:
        return ("Only continue sessions that hit the limit: changes nothing that is "
                "sent here. Your settings name a command (exec) that runs at each reset, "
                "and again (up to the retry limit) when no new usage window shows, "
                "without any check of the limits; what it does, typing into a terminal "
                "included, is up to that command.")
    return ("Only continue sessions that hit the limit: when on, "
            + limit_mode_hint(True, cfg.text, in_help=True).rstrip(".") + ". "
            + gate_detail(cfg)
            + "A session counts as cut off by Claude's last reply or error in its "
              "transcript, so one resumed by hand reads as cut off until Claude "
              "answers, and a limit whose reset time can't be read counts as reset, "
              "unless it is a model's cap. When off, " + limit_mode_hint(False, cfg.text))


def help_text_height(lines: int, screen_h: int, line_h: int, reserve: int):
    """``(rows, scrolls)`` for the "How it works" text: all ``lines`` when they fit
    in the screen's height less ``reserve`` (padding, Close, title bar), else as many
    as fit (at least 5) and a scroll bar, so no paragraph is out of reach. Pure."""
    fit = max(5, (screen_h - reserve) // max(1, line_h))
    return (lines, False) if lines <= fit else (fit, True)


def wrapped_lines(text: str, width: int, measure) -> int:
    """How many lines ``text`` takes wrapped at word breaks into ``width`` (as
    ``measure`` sizes a string; a blank line counts as one), the way Tk's word wrap
    does: a word with another after it stays on a line only if its space leaves a
    pixel free (one ending on the edge moves down), and a word wider than the line
    is broken across lines. Pure: Tk's own count of display lines needs the widget
    on screen, and the window must be sized first."""
    width = max(1, width)
    total = 0
    for para in text.split("\n"):
        words = para.split(" ")
        line, count = "", 1
        for i, word in enumerate(words):
            last = i == len(words) - 1
            candidate = word if not line else line + " " + word
            fits = measure(candidate) <= width if last else measure(candidate) < width
            if line and not fits:
                count, line = count + 1, word
            else:
                line = candidate
            wide = measure(word)
            if wide > width:  # broken between characters: the extra lines it fills
                # Tk puts whole characters on each line, so a line of it holds more
                # than width - widest char; counting by that, and taking its last
                # piece as a full line (the next word starts a new one), may count a
                # row more than Tk needs, never one less
                per_line = max(1, width - max(measure(c) for c in word) + 1)
                count += -(-wide // per_line) - 1
        total += count
    return total


def help_window_x(root_x: int, req_width: int, area) -> int:
    """The help window's left edge: beside the main window, kept inside the work
    area ``area`` (left, top, right, bottom) on both sides, so its scroll bar isn't
    off the right edge when the main window sits there. Pure."""
    return max(area[0], min(root_x, area[2] - req_width))


def gate_detail(cfg) -> str:
    """How finely the limit gate tells sessions apart in the main button's mode, as a
    sentence ending in a space (empty for exec, which types into no terminal). Pure."""
    if cfg.exec_cmd:
        return ""
    if cfg.keystroke_all and not cfg.tmux and osenv.detect() == osenv.WINDOWS:
        return ("Each session is judged by the newest Claude Code transcript recorded "
                "for its working folder, so sessions in one folder, or in folders whose "
                "paths give the same transcript folder name (such as foo.bar and "
                "foo-bar), share one answer: a finished one can be continued with one "
                "cut off, and one cut off can be held when another wrote after it. ")
    return ("This mode can't tell sessions apart: once any recently active session is "
            "parked on a spent limit, every session it reaches gets “%s”. "
            % short_message(cfg.text, _MAX_PROMPT_CHARS))


def _span(seconds: int) -> str:
    seconds = abs(int(seconds))
    if seconds and seconds % 60 == 0:
        return "%d min" % (seconds // 60)
    return "%d s" % seconds


def timing_explanation(cfg, sessions_drive: bool = False) -> str:
    """When the app continues, as the settings in force make it (the config file or
    a CLAUDE_CONTINUE_ environment variable): the promise not to continue before the
    time shown holds only with no fixed schedule and a buffer of 0 or more.
    ``sessions_drive``: the main button's watch lets the sessions start a continue
    with no window (watch._sessions_can_drive). Pure."""
    if cfg.at or cfg.every_hours:
        return ("Your settings (the config file or a CLAUDE_CONTINUE_ environment "
                "variable) set a fixed schedule (at or every_hours): watching continues "
                "on that schedule, not at the time shown.")
    if cfg.buffer < 0:
        return ("Your settings (the config file or a CLAUDE_CONTINUE_ environment "
                "variable) set a negative buffer: the app continues %s before a window's "
                "reset, and before a time you typed within five hours of it, at once if "
                "that has passed. A time typed further from any window%s is still not "
                "continued before. While watching, the time shown is the moment it "
                "continues." % (_span(cfg.buffer),
                                ", and the time a continue the sessions start with no "
                                "window waits for," if sessions_drive else ""))
    after = ("at the reset" if cfg.buffer == 0
             else "%s after it (the buffer)" % _span(cfg.buffer))
    sessions = (" When usage shows no window and the sessions report their reset, it "
                "continues at the time shown." if sessions_drive else "")
    return ("Nothing is typed into a terminal before the time shown. Before you start, the "
            "time is the reset; the app continues %s, at once if that has passed, and "
            "while watching the time shown is that moment.%s A time you typed is never "
            "continued before." % (after, sessions))


def parse_reset_input(raw_reset, text: str):
    """Pure core of the GUI "Fire at" commit: turn the typed text into a correction.

    Returns ``(offset_seconds, error)``:
    - ``(None, None)``  — no change to apply: no estimate yet, OR an empty field. An
      empty field is a no-op (NOT a clear), so an accidental blur/alt-tab mid-edit
      can't silently wipe a good correction — clearing is the explicit "use estimate".
    - ``(secs, None)``  — a valid HH:MM, parsed to a signed offset vs the estimate.
    - ``(None, msg)``   — invalid input; ``msg`` is the error to show.

    Kept Tk-free so the parse/validate branching is unit-testable (the widget glue
    in ``run()`` is not)."""
    if raw_reset is None or not text.strip():
        return (None, None)
    try:
        hh, mm = schedule.parse_hhmm(text)
    except ValueError:
        return (None, "enter a 24-hour time like 17:42")
    return (offset_from_clock(raw_reset, hh, mm), None)


# What moves the correction a newly typed time is measured from ("in force"): an
# action that settles the field, not a key (each key commits, so a half-typed value
# would become it) nor focus coming and going (alt-tab, a dialog closing).
_FIELD_SETTLED_BY = ("return", "start", "estimate", "settled")


def field_anchor(action: str, offset: int, entered: int) -> int:
    """The correction in force after ``action`` on the fire time field. Pure."""
    return offset if action in _FIELD_SETTLED_BY else entered


def reset_commit_state(raw_reset, text: str, current_offset: int, current_clock=None,
                       now: datetime | None = None, in_force: int | None = None):
    """Pure decision for committing the "Fire at" field: ``(offset, clock, error)``.

    ``clock`` is an ``(hour, minute)`` typed while there is no estimate to measure
    it against (ccusage still being asked, unavailable, or no window open): it is
    kept as typed and becomes an offset when an estimate arrives (see
    ``settle_clock``) or, if a watch starts first, on the first window the loop
    sees. It used to be dropped: the field was locked until an estimate came, and a
    time typed anyway went nowhere.

    - valid HH:MM, estimate   -> ``(new_offset, None, None)``
    - valid HH:MM, none       -> ``(current_offset, (hh, mm), None)``
    - EMPTY                   -> no change and NO error. An emptied field must clear
      a prior invalid-input flag (the start path refuses while it is set), and must
      not wipe a good time: clearing is the explicit "use estimate".
    - invalid time            -> no change, ``msg``.

    Kept Tk-free so this (the branch the start-watch gate depends on) is unit-tested."""
    if not text.strip():
        return (current_offset, current_clock, None)
    try:
        hh, mm = schedule.parse_hhmm(text)
    except ValueError:
        return (current_offset, current_clock, HINT_BAD_TIME)
    if raw_reset is None:
        return (current_offset, (hh, mm), None)
    shown = (raw_reset + timedelta(seconds=current_offset)).astimezone()
    if (shown.hour, shown.minute) == (hh, mm):
        # The time shown, read back: the same instant, not the HH:MM nearest the
        # estimate (on the night the clocks go back it can name the other 01:30).
        offset = current_offset
    else:
        offset = offset_from_clock(raw_reset, hh, mm)
    if in_force is None:
        in_force = current_offset
    # (Not for the correction in force — the one last settled by Return, Start, Use
    # estimate or a typed time settling (field_anchor): the shown time is
    # re-committed at every Start, and a kept correction whose time has come is the
    # user's — it fires now, as it always did.)
    if now is not None and offset != in_force and raw_reset + timedelta(seconds=offset) <= now:
        # The nearest HH:MM to the estimate has gone: a target in the past fires at
        # once, whatever the button said. The next one, if it is still a correction
        # of this window; otherwise say so.
        ahead = schedule.settle_typed_time(raw_reset, hh, mm, now)
        if ahead is None:
            return (current_offset, current_clock, HINT_PAST_TIME)
        offset = ahead
    if abs(offset) > _MAX_CORRECTION_S and offset != current_offset:
        # (Only a newly typed time: a correction already in force — from the config,
        # or the last one settled — is the user's, and the shown time re-commits at
        # Start.)
        # DECISION T12: a usage window is five hours long, so a time further than that
        # from its estimate is a typo (07:00 for 17:00), not a correction — and it
        # would be kept for every later window.
        return (current_offset, current_clock, HINT_FAR_TIME)
    return (offset, None, None)


# With no estimate a typed time means its nearest occurrence. One that came less than
# twelve hours ago, on the clock, has passed ("That time has passed"); it is never
# read as the same time tomorrow, which the field couldn't show and the sessions
# would wait a day for.
_TYPED_NEAREST = timedelta(hours=12)


def typed_instant(clock, old_clock, old_at, now: datetime):
    """The instant a typed time names: kept while the same time stays pending (so a
    re-read can't move it), else its next occurrence after ``now``. Pure."""
    if clock is None:
        return None
    if clock == old_clock and old_at is not None:
        return old_at
    return schedule.next_clock(now, clock[0], clock[1])


def came_on_the_clock(hh: int, mm: int, now: datetime) -> timedelta:
    """How long ago, on the local clock, it last showed HH:MM: measured to the
    reading typed, so a time in an hour the clocks skip counts from where it would
    have been. Pure."""
    wall = now.astimezone().replace(tzinfo=None)
    last = wall.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if last > wall:
        last -= timedelta(days=1)
    return wall - last


def commit_typed(offset, clock, old_clock, old_at, now: datetime, in_force: int = 0):
    """``(offset, clock, clock_at, error, in_force)`` for a typed time read with no
    estimate: the correction, the pending time, the instant it names, the error and
    the correction in force (``field_anchor``).

    The time pending already keeps its instant; once that has passed it is dropped
    with its correction and the one in force, as the loop drops it then, and
    ``HINT_PAST_TIME`` says so. A newly typed time means its nearest occurrence: one
    that came less than twelve hours ago on the clock has passed and is refused like
    every other refusal, leaving the pending time and the corrections as they were
    (a half-typed 10:3 on the way to another time mustn't wipe a good 11:00). Pure."""
    if clock is None:
        return (offset, None, None, None, in_force)
    if clock == old_clock and old_at is not None:
        if old_at <= now:
            return (0, None, None, HINT_PAST_TIME, 0)
        return (offset, clock, old_at, None, in_force)
    if (old_at is not None and old_at > now
            and typed_instant(clock, None, None, now) == old_at):
        # Another reading of the same instant: 03:30 typed for a night the clocks
        # skip it is kept for 04:30 and the field is repainted 04:30, which is read
        # back here. The pending time, not a new one counted from its own reading.
        return (offset, clock, old_at, None, in_force)
    if came_on_the_clock(clock[0], clock[1], now) < _TYPED_NEAREST:
        return (offset, old_clock, old_at, HINT_PAST_TIME, in_force)
    return (offset, clock, typed_instant(clock, old_clock, old_at, now), None, in_force)


def typed_time_fate(bad: bool, clock, clock_at, now: datetime, *, focused: bool) -> str:
    """What to do with a pending typed time on a tick or at Start: ``"keep"`` it
    while its moment hasn't passed. Once it has, ``"drop"`` it (the field is
    repainted, unless it holds an entry with an error, which keeps its text and its
    error: only the time behind it goes), or with the cursor in a field showing no
    error ``"refuse"`` it (the text stays, with "That time has passed" and Start
    disabled, as for a passed time typed afresh). Pure."""
    if not typed_time_expired(clock, clock_at, now):
        return "keep"
    return "refuse" if focused and not bad else "drop"


def typed_time_expired(clock, clock_at, now: datetime) -> bool:
    """Whether a pending typed time's moment has passed. Pure."""
    return clock is not None and clock_at is not None and clock_at <= now


def recheck_field(pending_before, pending_after, *, focused: bool,
                  dropped: bool = False) -> bool:
    """Whether the field's own text must be checked again: a pending time just
    settled while the cursor is in the field, so the text isn't repainted and may
    name a time the window no longer runs on; or one was dropped for the estimate
    (``dropped``, over five hours from it), wherever the cursor is: then the time
    typed stays in the field with the reason it can't be used, not silently
    replaced by the estimate. Pure."""
    return (focused or dropped) and pending_before is not None and pending_after is None


def dropped_field_text(pending, *, far: bool, editing: bool, bad: bool, current: str):
    """The text to put in the field as a pending typed time is dropped (``far``: over
    five hours from the estimate), or None to leave it: the time typed, unless the
    user is editing the field, it holds a newer entry with an error (``bad``: kept,
    with its own error), or already says it. While watching the field showed the
    watch's time (the typed one plus the buffer), and the error must stand beside
    the time the user typed. Pure."""
    if not far or pending is None or editing or bad:
        return None
    typed = "%02d:%02d" % (pending[0], pending[1])
    return None if current == typed else typed


def too_far_to_settle(raw_reset, clock, now: datetime, clock_at=None) -> bool:
    """Whether a pending typed time can't settle on this estimate (over five hours
    from it): :func:`settle_clock` then drops it. Pure."""
    return clock is not None and raw_reset is not None and schedule.settle_pending(
        raw_reset, clock[0], clock[1], now, at=clock_at) is None


def settled_field_text(typed: str, shown: str):
    """The text to put in the field after a pending time settled under the cursor:
    ``shown`` when the complete time typed names another wall time than the one in
    use (a time in the hour the clocks skip), else None (leave the text). Pure."""
    if not re.fullmatch(r"\d{1,2}:\d{2}", typed.strip()):
        return None  # still being typed
    try:
        typed_hm = schedule.parse_hhmm(typed)
        shown_hm = schedule.parse_hhmm(shown)
    except ValueError:
        return None
    return shown if typed_hm != shown_hm else None


def settle_field(raw_reset, offset: int, clock, entered: int,
                 now: datetime | None = None, clock_at: datetime | None = None):
    """:func:`settle_clock`, and the correction in force with it: a pending time
    settled into a correction is the one a newly typed time is measured from (left
    behind, the old one would let a past time through as "already in force"). Pure."""
    new_offset, new_clock = settle_clock(raw_reset, offset, clock, now, clock_at)
    if clock is not None and new_clock is None:
        entered = field_anchor("settled", new_offset, entered)
    return new_offset, new_clock, entered


def settle_clock(raw_reset, offset: int, clock, now: datetime | None = None,
                 clock_at: datetime | None = None):
    """``(offset, clock)`` once an estimate is known: a pending typed time becomes
    the offset from that estimate, by the rule the loop uses
    (:func:`schedule.settle_pending`: the instant kept for it, ``clock_at``, when it
    fits; else the nearest HH:MM), never a moment already past, and not one
    more than five hours from the estimate — that one is dropped for the estimate.
    Unchanged while there is no estimate. Pure."""
    if clock is None or raw_reset is None:
        return (offset, clock)
    settled = schedule.settle_pending(raw_reset, clock[0], clock[1],
                                      now or datetime.now(timezone.utc), at=clock_at)
    return (0 if settled is None else settled, None)  # 0: the estimate itself


def reset_controls_state(*, watching: bool, offset: int, pending: bool = False,
                         bad: bool = False, estimate: bool = True):
    """``(entry_enabled, estimate_btn_enabled)`` for the "Fire at" controls. The field
    takes a time whenever no watch runs — with or without an estimate (it used to
    open only once ccusage had answered, so at every start it was locked for as long
    as that took, and for good when there was no window or no ccusage). It locks
    while a watch runs, because settings apply at start. "Use estimate" is live when
    there is something to go back from: a correction, a typed time still waiting
    for an estimate, or, when there is an estimate to go back to, an entry with an
    error (the estimate's own time typed and passed is refused, and "Use estimate"
    is then the way back). Pure, so the lock logic is unit-tested apart from Tk."""
    entry_enabled = not watching
    btn_enabled = not watching and (offset != 0 or pending or (bad and estimate))
    return (entry_enabled, btn_enabled)


def shown_time(raw_reset, offset: int, clock):
    """The instant the main button showed at Start, when it is a correction of an
    estimate: the watch's floor for a fire the sessions start with no window. None
    for a pending typed time (its own instant is the floor) or no estimate. Pure."""
    if clock is not None or raw_reset is None:
        return None
    return raw_reset + timedelta(seconds=offset)


def entry_state_change(current: str, enabled: bool):
    """The state to give the "Fire at" field, or None when it has it: applied
    whether or not the field has the keyboard (Tk lets a disabled field keep
    focus, so one clicked during a watch stayed locked after it). Pure."""
    want = "normal" if enabled else "disabled"
    return None if str(current) == want else want


def stop_before_remove(controller, timeout: float = 30) -> str | None:
    """Stop the window's watch and let go of its log before Remove deletes the
    folder it is in. The reason Remove must not go on, or None: a watch still
    running after ``timeout`` could fire, and holds what Remove would delete.
    For a worker thread, not the UI thread (it waits)."""
    controller.stop(timeout=timeout)
    if controller.is_watching():
        return ("The watch didn't stop in time, so nothing was removed. "
                "Try Remove again in a moment.")
    controller.close_log()
    return None


def remove_outcome(summary, errs):
    """``(phase, error)`` for the window after Remove, with the reasons Remove
    logged, which the window used to drop. Pure.

    - "error": the app itself survives (frozen, its deletion not scheduled). "What
      it could" when a step before the app's own deletion failed too.
    - "done_warn": done, but steps failed, and nothing waits for the window to
      close (no delete helper): the window shows them before it closes.
    - "done": done, or the delete helper waits for the window, which then closes
      at once (the helper's wait is capped; a dialog could outlast it)."""
    from .selfremove import BUNDLE_NOT_SCHEDULED
    # DECISION U28: said in every outcome where the agent couldn't be shown removed
    settings = (" Your settings are kept: the agent couldn't be shown removed, and it "
                "runs with them." if summary.get("kept_settings") else "")
    if not (summary["frozen"] and not summary["bundle_scheduled"]):
        if errs and not summary["bundle_scheduled"]:
            return ("done_warn", "Removed what it could.%s These steps failed:\n\n"
                    % settings + "\n".join(errs))
        return ("done", None)
    if summary.get("kept"):  # DECISION U28
        text = ("Removed what it could, and kept the app so Remove can run again "
                "once this is fixed.")
    elif summary.get("agent_failed"):
        # not "delete it manually": an agent that may still be there runs it
        text = "Removed what it could, but couldn't delete the app itself."
    elif [e for e in errs if not e.startswith(BUNDLE_NOT_SCHEDULED)]:
        text = ("Removed what it could, but couldn't delete the app itself — "
                "please delete it manually.")
    else:
        text = ("Removed your settings and the background agent, but couldn't "
                "delete the app itself — please delete it manually.")
    text += settings
    if summary.get("bundle"):
        text += "\n%s" % summary["bundle"]
    if errs:
        text += "\n\n" + "\n".join(errs)
    return ("error", text)


def begin_apply(upd, info, preflight) -> bool:
    """Start an update in the window's state ``upd``: ``preflight`` first, so what
    would stop it after the download is said before "downloading…" (any exception
    becomes the error shown, not a dead update poll). True when the download may
    begin."""
    try:
        preflight()
    except Exception as e:  # noqa: BLE001 - surfaced in the UI
        upd["error"] = str(e)
        upd["phase"] = "error"
        return False
    upd["phase"] = "applying"
    upd["msg"] = "downloading %s…" % info.latest
    return True


def begin_update_check(upd, *, auto: bool, now: float) -> bool:
    """Decide what a click on Update (``auto`` False) or a background re-check
    (``auto`` True) does to the update state ``upd``. Returns True when a new
    check should start; mutates ``upd`` either way. Pure apart from ``upd``.

    A click while a background check is running takes it over: it becomes a manual
    check, so its answer is shown — and the status line says so at once. It used to
    stay blank (background checks say nothing) while the button went grey, so the
    click looked ignored."""
    if upd["phase"] != "idle":
        # Busy, or a result is waiting to be handled: don't drop it. But a click
        # during a background check asks for its answer, so it becomes a manual one.
        if not auto and upd["phase"] in ("checking", "checked"):
            upd["auto"] = False
            if upd["phase"] == "checking":
                upd["msg"] = "checking for updates…"
        return False
    if auto and upd["failed"]:
        return False  # it would wipe the failure, whose text may be the way to recover
    if auto:
        # debounce periodic/focus re-checks; a manual click is never debounced
        if not should_auto_recheck(upd.get("last_auto"), now):
            return False
        upd["last_auto"] = now
    upd["phase"] = "checking"
    upd["failed"] = False
    upd["info"] = None
    upd["error"] = None
    upd["auto"] = auto
    upd["msg"] = "" if auto else "checking for updates…"
    return True


def update_prompt_text(info, *, watching: bool) -> str:
    """The question before an update. It restarts the app, which ends a running
    watch: a fire due meanwhile is missed, and the new version doesn't start one
    again. That was said nowhere, and a firing was missed that way. Pure."""
    text = "%s is available (you have v%s).\nDownload it and restart now?" % (
        info.latest, info.current)
    if watching:
        text += ("\n\nThis stops the watch. After the restart, press the wait button "
                 "again, or it won't continue anything.")
    return text


# DECISION U3: an update restarts the app, which ends a running watch, and a fire due
# meanwhile is missed. So while a watch runs the app doesn't update: it says to stop
# the watch first. (Carrying the watch across the restart was tried and dropped: the
# new run can't know which fires the old one made, so it either repeats one or
# skips one.)
UPDATE_WAITS_FOR_WATCH = ("%s is ready, but updating restarts the app, which would "
                          "stop the watch and miss its time.\n\nPress Stop watching "
                          "first (after the continue you are waiting for, if you "
                          "like), then Update.")


# The update phases after which the app restarts: no watch may start in them.
UPDATE_RESTARTING = ("applying", "done", "quitting")


NOTE_UPDATING = "Updating: start after restart"
NOTE_REMOVING = "Removing claude-continue"  # status: Start is off while it runs


def can_start_watch(update_phase: str, remove_phase: str = "idle") -> bool:
    """False while an update installs (the restart would end the watch), or while
    Remove runs (it deletes what a watch uses). Pure."""
    return update_phase not in UPDATE_RESTARTING and remove_phase == "idle"


def idle_note_kind(update_phase: str, remove_phase: str) -> str:
    """Which line goes under the main button while idle: "removing" from Remove's
    start until its outcome is shown (the buttons are off all that time: the line
    says why), "updating" while an update installs (DECISION U3), else "idle".
    Pure."""
    if remove_phase != "idle":
        return "removing"
    if update_phase in UPDATE_RESTARTING:
        return "updating"
    return "idle"


def idle_line(kind: str, *, error: bool):
    """What paint_idle_note paints for idle_note_kind's ``kind``: None to leave a
    watch's error as it is (refresh paints it), else the kind. Remove running says
    so over an error; an update's line or the idle note doesn't. Pure."""
    if error and kind != "removing":
        return None
    return kind


def stopped_note(*, error: bool, removing: bool) -> str:
    """The line under the buttons when a watch has failed or is stopping: "removing"
    while Remove runs (over the error, and while the watch it stopped winds down),
    else "error" when there is one, else "". Pure."""
    if removing:
        return "removing"
    return "error" if error else ""


def tell_error_now(line: str, told, error) -> bool:
    """Whether a watch's error is told now (marked told, with a dialog when its line
    is cut): once, and only when it is the line shown, not while Remove's line
    stands in its place. Pure."""
    return line == "error" and told != error


def update_action(kind: str, *, auto: bool, watching: bool) -> str:
    """What an Update check leads to: "ask" (the install question), "wait" (a watch
    runs: say to stop it first) or "report" (status only). Pure."""
    if kind != "prompt" or auto:
        return "report"
    return "wait" if watching else "ask"


def update_button_color(info, *, frozen):
    """Tint for the Update button: green when an installable update is available,
    gray when up-to-date (or not installable), None when unknown (no check yet /
    error) so the caller leaves the default."""
    if info is None or info.error:
        return None
    kind, _ = update_decision(info, frozen=frozen)
    return _BTN_UPDATE_AVAILABLE if kind == "prompt" else _BTN_UP_TO_DATE


def update_button_label(info, *, frozen):
    """Button text carrying a COLOUR GLYPH, because macOS's native Tk button
    ignores fg/bg — an emoji dot is the only colour that reliably renders there.
    🟢 = an installable update is waiting; ✓ = up to date; ⟳ = unknown/checking."""
    if info is not None and not info.error:
        kind, _ = update_decision(info, frozen=frozen)
        if kind == "prompt":
            return "🟢  Update"
        if not info.newer:
            return "✓  Up to date"
    return "⟳  Update"


def watch_explanation(cfg) -> str:
    """Plain-language description of what 'Start watching' will do, given the
    config. Shown in the idle state so the user knows the effect before clicking.
    Pure (no Tk) so it's unit-testable."""
    when = "When you start watching, claude-continue waits for your Claude usage window to reset, then "
    if cfg.start_window:
        return when + ("opens a fresh window headlessly (no terminals touched) — keeping your "
                       "5-hour windows back-to-back. It opens one right away if you have none.")
    if cfg.exec_cmd:
        return when + ("runs `%s` headlessly — so work resumes the instant your quota refreshes." % cfg.exec_cmd)
    # Windows "continue all": writes `continue` straight into each Claude process's
    # console input (no focus, any tab/pane/window). tmux wins over it (action._resume).
    if cfg.keystroke_all and not cfg.tmux and osenv.is_windows():
        # "every running Claude session" is only true with the limit switch off, and
        # it is the sentence people read before clicking — so it has to track the
        # switch rather than describe one mode for both.
        who = ("every running Claude session" if not cfg.require_limit
               else "the Claude sessions that have actually hit their limit")
        return when + ('sends “%s” to %s — it writes it straight into '
                       'each one’s input, so it works whether they’re separate windows, tabs, or '
                       'split panes, without stealing focus.' % (cfg.text, who))
    # --keystroke is the Windows/WSL path: it types into a single titled window
    # (no session/skip-busy concept). tmux wins over it (matches action._resume),
    # and on macOS keystroke is a no-op that falls through to the iTerm2 broadcast.
    if cfg.keystroke and not cfg.tmux and osenv.detect() in (osenv.WINDOWS, osenv.WSL):
        return when + ('types “%s” into the “%s” window — so paused work resumes the instant your quota refreshes.'
                       % (cfg.text, cfg.window_title))
    if cfg.session:
        target = "the “%s” session" % cfg.session
    elif cfg.tmux:
        target = "Claude panes running in tmux"
    else:
        target = "idle Claude sessions in iTerm2"
    body = ('sends “%s” to %s — so paused work resumes the instant your quota refreshes. ' % (cfg.text, target))
    if cfg.force:
        body += "Busy sessions are nudged too (force is on)."
    elif cfg.skip_busy:
        body += "Busy sessions are skipped; only idle ones are nudged."
    else:
        body += "All matched sessions are nudged (skip-busy is off)."
    return when + body


def short_message(text, limit: int = _MAX_MESSAGE_CHARS) -> str:
    """``text`` on one line and cut to a length the window has room for. Pure."""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[:limit - 1].rstrip() + "…"


def dialog_text(text):
    """``text`` cut to what a dialog can show on a short screen: Tk's own don't scroll,
    so an endless one would push its OK button off. Keeps both ends, because that is
    where the failure's name and its reason or recovery steps are. Returns
    ``(text, cut)``, ``cut`` telling whether anything was left out. Pure."""
    text = str(text)
    if len(text.splitlines()) > _MAX_DIALOG_LINES:
        text = " ".join(text.split())
    if len(text) <= _MAX_DIALOG_CHARS:
        return text, False
    head = _MAX_DIALOG_CHARS // 3
    tail = _MAX_DIALOG_CHARS - head - len(_DIALOG_CUT)
    return text[:head].rstrip() + _DIALOG_CUT + text[-tail:].lstrip(), True


def is_shortened(text) -> bool:
    """Whether short_message drops part of ``text``, so it must be shown in full
    somewhere else. Pure."""
    return len(" ".join(str(text).split())) > _MAX_MESSAGE_CHARS


def fallback_area(pos, width, screen):
    """The (left, top, right, bottom) a window may use when the OS can't tell us.
    Pure. Only the primary screen's size is known, so a window whose title bar is
    centred outside it is on some other monitor: assume one of the same size starting
    at the window, which still bounds its growth but never moves it."""
    x, y = pos
    usable_h = screen[1] - 2 * _SCREEN_MARGIN_PX
    if 0 <= x + width // 2 < screen[0] and 0 <= y < screen[1]:
        return 0, _SCREEN_MARGIN_PX, screen[0], _SCREEN_MARGIN_PX + usable_h
    return x, y, x + screen[0], y + usable_h


def _windows_work_area(hwnd):  # pragma: no cover - needs a real window
    """(left, top, right, bottom) of the monitor the window is mostly on, minus the
    taskbar wherever it is docked. None if Windows won't say."""
    try:
        import ctypes
        from ctypes import wintypes

        class MonitorInfo(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

        # A private handle: argtypes set on the shared ctypes.windll would leak.
        user32 = ctypes.WinDLL("user32")  # type: ignore[attr-defined]  # Windows-only
        user32.MonitorFromWindow.restype = wintypes.HANDLE
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
        info = MonitorInfo()
        info.cbSize = ctypes.sizeof(MonitorInfo)
        monitor = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return None
        work = info.rcWork
        return work.left, work.top, work.right, work.bottom
    except (OSError, AttributeError, ValueError):
        return None


def opening_size(need, area, chrome=_HIDDEN_CHROME, controls_w=0):
    """The (size, minimum size) to open the window with, each a (w, h). Pure.

    The baseline or what the content needs, whichever is larger, but never more than
    ``area`` holds: a window that opens too big stays too big, since fitted_geometry
    only grows. The minimum gives way too, or it would force the size back up.

    ``chrome`` is what the title bar and borders add. It can't be measured until the
    window is shown, so it defaults to, and is never taken as less than, an estimate.

    ``controls_w`` is the width the widest row of controls needs (the footer, the time
    row): the minimum width is never less, so narrowing the window can't cut a
    control at 150-200% scaling, where a fixed minimum was too small. Text wraps or
    gives way; controls don't."""
    left, top, right, bottom = area
    room = (right - left - max(chrome[0], _HIDDEN_CHROME[0]),
            bottom - top - max(chrome[1], _HIDDEN_CHROME[1]))
    size = (min(max(_BASE_SIZE[0], need[0]), room[0]), min(max(_BASE_SIZE[1], need[1]), room[1]))
    return size, (min(max(_MIN_SIZE[0], controls_w), room[0]), min(_MIN_SIZE[1], room[1]))


def height_to_give(heights, deficit):
    """How many pixels each row that can shrink gives up when the window is ``deficit`` px too
    short. ``heights`` lists what the rows ask for, least important first; each is
    used up before the next one is touched. Pure."""
    given = []
    for height in heights:
        take = max(0, min(height, deficit))
        given.append(take)
        deficit -= take
    return given


def shrink_gaps(gaps, short):
    """``gaps`` (px) reduced evenly until they free at least ``short`` px, or are all
    gone. Pure."""
    total = sum(gaps)
    if short <= 0 or total <= 0:
        return list(gaps)
    return [gap * max(0, total - short) // total for gap in gaps]


def capped_in(need, area, chrome=(0, 0)):
    """The (w, h) of ``area`` if it is too small for ``need`` plus ``chrome``, else
    None. Pure. Remembered so that a window cut to a small screen is fitted afresh once
    it is on a different-sized one; any other window keeps the size the user gave it."""
    room = (area[2] - area[0], area[3] - area[1])
    if need[0] + chrome[0] > room[0] or need[1] + chrome[1] > room[1]:
        return room
    return None


def fitted_geometry(need, seen, size, pos, area, chrome=(0, 0)):
    """Decide how the window must change so its content fits: ``(w, h, x, y)``, or
    None to leave it alone. Pure (no Tk) so it's unit-testable.

    ``need`` is the size the content asks for now and ``seen`` the largest size
    already fitted (None before the first fit). ``size`` is the window's current
    content size and ``pos`` its frame position; ``chrome`` is what the title bar and
    borders add to the size. ``area`` is the (left, top, right, bottom) it may use.

    Only ever grows, and only when the content asks for more than it ever has — so a
    window the user deliberately made smaller isn't fought on every refresh. Growth is
    capped to the area, and a window whose bottom edge would land below it is moved
    up: the action buttons live at that edge, so running off it hides exactly what
    growing was meant to reveal. Each axis moves only if that axis grew."""
    seen_w, seen_h = seen or (0, 0)
    (w, h), (x, y) = size, pos
    left, top, right, bottom = area
    if need[0] > seen_w:
        w = max(w, min(need[0], right - left - chrome[0]))
        # min() against the current x: never pulled rightwards, so a window snapped to
        # the left edge keeps the slightly negative x its invisible border gives it.
        x = min(x, max(left, right - chrome[0] - w))
    if need[1] > seen_h:
        h = max(h, min(need[1], bottom - top - chrome[1]))
        y = min(y, max(top, bottom - chrome[1] - h))
    if (w, h) == tuple(size) and (x, y) == tuple(pos):
        return None
    return w, h, x, y


def run(stale_warning: str | None = None) -> None:  # pragma: no cover - exercised manually; logic lives in WatchController
    """Open the toggle window. Imports tkinter lazily so the rest of the package
    doesn't require a display.

    ``stale_warning`` (if set) is shown in a Tk dialog once the window is up. It
    can only originate from a frozen Windows build, which is windowed (no console),
    so printing it to stdout would silently vanish — the GUI is the only sink the
    user will actually see."""
    import tkinter as tk
    from tkinter import messagebox, ttk

    controller = WatchController(log_path=_default_gui_log_path())
    # Config is snapshotted once at startup; edits to the config file / env take
    # effect on the next launch, not mid-session. effective_cfg defaults Windows/WSL
    # to keystroke (so "Continue terminals" works zero-config) and is applied once
    # here, so the pre-watch explanation and the keystroke action agree. (The
    # instances panel is an independent view of running processes, not the action.)
    app_cfg = effective_cfg(resolve())
    # heterogeneous UI state bags mutated by worker threads, read on the main thread
    # "source": what the estimate is — "checking" until ccusage first answers, then
    # "window", "none" (no window open) or "unavailable".
    poll: dict[str, Any] = {"reset_at": None, "note": "", "busy": False, "source": "checking",
                            "sessions": None, "sessions_note": "", "sessions_busy": False,
                            # cwd -> limits.LimitState for the listed instances; None
                            # when the gate is off (nothing to report per session).
                            "states": None}
    # self-update state machine: idle -> checking -> checked -> [applying -> done] / error
    # `auto` marks a background (startup) check that colours the button without prompting.
    upd: dict[str, Any] = {"phase": "idle", "info": None, "msg": "", "error": None, "auto": False,
                           "failed": False}  # an install failed and its message still stands
    # self-removal state: idle -> removing -> done (quit; the helper deletes the app) / error
    rem: dict[str, Any] = {"phase": "idle", "error": None}
    press: dict[str, Any] = {"now": None}  # the moment of a Start press, while it is read
    # which mode the running watch is in, so the right button shows "Stop"; "offset"
    # is the correction the running worker was started with — the countdown reads this
    # snapshot (not the live field), so a mid-watch edit can't make the label lie.
    watch_mode: dict[str, Any] = {"quota": False, "offset": 0, "clock": None,
                                  "clock_at": None}
    # user override of the fire time: a signed second correction to ccusage's reset
    # estimate (the "Fire at" field). Seeded from config (rounded to whole minutes —
    # the field is minute-granular) so a CLI/env value pre-fills it; a junk config
    # value degrades to 0 rather than crashing the zero-config GUI at startup. "bad"
    # holds a pending invalid-input note so refresh() doesn't wipe it.
    try:
        _seed_offset = int(round(float(app_cfg.reset_offset) / 60.0)) * 60
    except (TypeError, ValueError):
        _seed_offset = 0
    # "clock": an (hour, minute) typed while there was no estimate (reset_commit_state)
    override: dict[str, Any] = {"offset": _seed_offset, "bad": False, "clock": None,
                                "entered": _seed_offset, "clock_at": None}
    # "seen": largest content size the window has been fitted to, None until the first
    # fit; "capped": see capped_in; "told"/"warned": the watch error, and whether the current run of warnings,
    # was already taken care of (see tell_if_hidden)
    layout: dict[str, Any] = {"seen": None, "capped": None, "told": None, "warned": False}

    root = tk.Tk()
    # Hidden until the content is laid out and measured: the height it needs depends on
    # fonts, DPI and how the hints wrap, so no hard-coded size can be trusted to show
    # the buttons. Sized and shown at the end of run(); fit_to_content() grows it later.
    root.withdraw()
    root.title("claude-continue")
    root.resizable(True, True)

    palette = _PALETTE
    fonts = _build_fonts(root)
    _build_style(root, fonts, palette)
    # Pixel sizes below are for 96 dpi; scaled with the display (125–200 %) so a
    # wrapped line or the check box doesn't stay 100 %-sized beside bigger text.
    ui_scale = max(1.0, root.winfo_fpixels("1i") / 96.0)

    def px(n):
        return int(round(n * ui_scale))

    ttk.Style(root).configure("Body.TCheckbutton", indicatorsize=px(12),
                              indicatormargin=(0, 0, px(6), 0))
    root.configure(background=palette["bg"])

    # One padded container holds everything on a 4/8/16/24 spacing grid.
    pad = tuple(px(n) for n in _PADDING)
    outer = ttk.Frame(root, style="App.TFrame", padding=pad)
    outer.pack(fill="both", expand=True)

    # Every widget placed directly in `outer` gets its row in one table further down
    # ("Window layout"), which also decides what gives way when space runs out.
    # One spacing scale: 4, 8, 16, 24. Everything left-aligned in one column.

    # The state, in one line: a small dot and a word.
    header = ttk.Frame(outer, style="App.TFrame")
    dot = px(_DOT_PX)
    dot_canvas = tk.Canvas(header, width=dot, height=dot, highlightthickness=0,
                           background=palette["bg"], bd=0)
    dot_canvas.pack(side="left", padx=(0, px(8)))
    dot_item = dot_canvas.create_oval(1, 1, dot - 1, dot - 1,
                                      fill=palette["idle"], outline=palette["idle"])

    def set_dot(color):
        dot_canvas.itemconfig(dot_item, fill=color, outline=color)

    status = ttk.Label(header, text="Not watching", style="Status.TLabel")
    status.pack(side="left")

    # The fire time: the largest thing in the window, the time left beside it, and
    # one small control back to the estimate. It takes a time whenever no watch runs.
    caption = ttk.Label(outer, text="CONTINUE AT", style="Caption.TLabel")
    time_row = ttk.Frame(outer, style="App.TFrame")
    reset_entry = ttk.Entry(time_row, width=5, font=fonts["time"], style="Time.TEntry")
    reset_entry.pack(side="left")
    time_left = ttk.Label(time_row, text="", style="Left.TLabel")
    reset_estimate_btn = ttk.Button(time_row, text="Use estimate", style="Link.TButton")
    reset_estimate_btn.pack(side="right")  # before the countdown: the control keeps its width
    time_left.pack(side="left", padx=(px(16), 0))
    reset_hint = ttk.Label(outer, text="", style="Hint.TLabel", wraplength=px(400),
                           justify="left", anchor="w")

    # Limit-mode switch: continue ONLY the sessions Claude cut off, or every
    # terminal. Persisted on toggle (config.save_setting): the GUI is the only
    # interface most people use, and a mode that silently reverted every restart
    # would be worse than no switch. What each mode does is in its tooltip.
    limit_var = tk.BooleanVar(value=bool(app_cfg.require_limit))
    limit_frame = ttk.Frame(outer, style="App.TFrame")
    limit_check = ttk.Checkbutton(limit_frame, text=LIMIT_MODE_LABEL, variable=limit_var,
                                  style="Body.TCheckbutton")
    limit_check.pack(anchor="w")
    # Says something only when the switch couldn't be saved.
    limit_hint = ttk.Label(outer, text="", style="Hint.TLabel", wraplength=px(400),
                           justify="left", anchor="w")

    # Mirror of limit_var readable off the UI thread. Tk variables are backed by the
    # Tcl interpreter and are NOT thread-safe: the session poller runs in a worker
    # thread and needs to know the mode, and calling limit_var.get() there can raise
    # "main thread is not in main loop" or corrupt interpreter state.
    limit_state: dict[str, Any] = {"on": bool(app_cfg.require_limit), "save_failed": False}

    def on_limit_toggle():
        # Persist immediately: the toggle IS the decision, and there is no separate
        # save step in this window.
        limit_state["on"] = bool(limit_var.get())
        limit_state["save_failed"] = not config_mod.save_setting(
            "require_limit", limit_state["on"])
        if not limit_state["on"]:
            # Drop the limit answers with the mode that produced them. They are only
            # refreshed on the session poll (up to 15s away), and a row left amber or
            # green after the gate is off claims a limit the panel no longer reads.
            poll["states"] = None
        poll_sessions()  # repaint against the new mode now, not on the next tick
        render_limit_mode()
        if limit_state["save_failed"]:
            tell_if_hidden(limit_hint, "Setting not saved", limit_hint.cget("text"))

    limit_check.config(command=on_limit_toggle)

    def render_limit_mode():
        limit_hint.config(text=LIMIT_NOT_SAVED
                          if limit_state["save_failed"] else "")
        tips[limit_check] = limit_mode_hint(limit_state["on"], app_cfg.text,
                                            exec_cmd=app_cfg.exec_cmd)
        watching = controller.is_watching() or controller.is_stopping()
        limit_check.config(
            state="normal" if limit_mode_enabled(watching=watching) else "disabled")

    # The one primary action. While a watch runs, the same place shows the state, the
    # fire time and the way to stop (the panel), so the button that starts a wait
    # never doubles as the one that ends it.
    action_cell = ttk.Frame(outer, style="App.TFrame")
    button = ttk.Button(action_cell, text=primary_label(""), style="Primary.TButton")
    watch_panel = ttk.Frame(action_cell, style="App.TFrame")
    # Stop packed first: pack hands out width in packing order, so a long state line
    # wraps rather than squeezing the control out.
    stop_button = ttk.Button(watch_panel, text=STOP_LABEL, style="Secondary.TButton")
    stop_button.pack(side="right")
    panel_text = ttk.Label(watch_panel, text="", style="Status.TLabel", justify="left",
                           anchor="w", wraplength=px(280))
    panel_text.pack(side="left", fill="x", expand=True)
    button.pack(fill="x")
    note = ttk.Label(outer, text="", style="Note.TLabel", wraplength=px(400),
                     justify="left", anchor="w")

    # Sessions as their own bordered card on a white surface, monospaced so the
    # name … PID columns line up. One label PER ROW: a Tk label carries a single
    # foreground, and the limited rows are painted differently (instance_tone). The
    # pool grows on demand and unused rows are grid_remove()d.
    card = ttk.Frame(outer, style="Card.TFrame", padding=12)
    card.columnconfigure(0, weight=1)
    session_rows: list[Any] = []

    def session_row(i):
        while len(session_rows) <= i:
            row = ttk.Label(card, text="", style="Mono.TLabel",
                            justify="left", anchor="w", wraplength=px(460))
            row.grid(row=len(session_rows), column=0, sticky="w")
            session_rows.append(row)
        return session_rows[i]

    _ROW_TINTS = {ROW_LIMITED: palette["row_limited"], ROW_COVERED: palette["row_covered"]}

    def render_panel(rows):
        for i, (text, tone) in enumerate(rows):
            row = session_row(i)
            row.config(text=text, foreground=_ROW_TINTS.get(tone, palette["text"]))
            row.grid()
        for row in session_rows[len(rows):]:
            row.grid_remove()

    render_panel([("Claude instances: checking…", None)])

    # The quieter second way to use the app.
    quota_button = ttk.Button(outer, text=QUOTA_LABEL, style="Secondary.TButton")

    update_status = ttk.Label(outer, text="", style="Hint.TLabel",
                              anchor="w", justify="left", wraplength=px(400))
    footer = ttk.Frame(outer, style="App.TFrame")
    # The right-hand controls are packed first, so they keep their width (see above).
    remove_button = ttk.Button(footer, text="Remove app…", style="Link.TButton")
    remove_button.pack(side="right")
    update_button = ttk.Button(footer, text="⟳  Update", width=14, style="Update.TButton")
    update_button.pack(side="right", padx=(0, px(8)))
    help_button = ttk.Button(footer, text="How it works", style="Link.TButton")
    help_button.pack(side="left")

    # Tooltips: on hover AND on keyboard focus, so they reach the keyboard too.
    def primary_tip():
        return watch_explanation(replace(app_cfg, start_window=False,
                                         require_limit=limit_state["on"]))

    tips: dict[Any, Any] = {
        reset_entry: "A 24-hour time. It is kept as a difference from the estimate "
                     "and used for later windows too.",
        reset_estimate_btn: "Drop your time and fire at the estimate.",
        button: primary_tip,  # read when shown: it follows the limit switch
        quota_button: "Opens a fresh usage window at each reset. Types into no terminal.",
        stop_button: "Stops waiting. Nothing is sent.",
        help_button: "What the app does, in full.",
        remove_button: "Removes the app, its settings and its logs.",
        update_button: "Checks for a new version and asks before installing it. "
                       "Not while watching.",
    }
    tip_state: dict[str, Any] = {"win": None, "job": None}

    def hide_tip(_e=None):
        if tip_state["job"] is not None:
            root.after_cancel(tip_state["job"])
            tip_state["job"] = None
        if tip_state["win"] is not None:
            tip_state["win"].destroy()
            tip_state["win"] = None

    def show_tip(widget):
        tip_state["job"] = None
        text = tips.get(widget)
        if callable(text):
            text = text()
        if not text or not widget.winfo_ismapped():
            return
        if widget is reset_entry and override["bad"]:
            return  # it would sit on the error under the field, which says more
        win = tk.Toplevel(root)
        win.wm_overrideredirect(True)
        frame = ttk.Frame(win, style="Card.TFrame", padding=(8, 4))
        frame.pack()
        ttk.Label(frame, text=text, style="Tip.TLabel", wraplength=px(320),
                  justify="left").pack()
        win.update_idletasks()
        x = widget.winfo_rootx()
        y = widget.winfo_rooty() + widget.winfo_height() + 4
        if y + win.winfo_reqheight() > root.winfo_screenheight():
            y = widget.winfo_rooty() - win.winfo_reqheight() - 4
        win.wm_geometry("+%d+%d" % (x, y))
        tip_state["win"] = win

    def schedule_tip(widget):
        hide_tip()
        tip_state["job"] = root.after(500, show_tip, widget)

    def tip_on(widget: Any) -> None:
        def show(_e: Any) -> None:
            schedule_tip(widget)
        widget.bind("<Enter>", show, add="+")
        widget.bind("<FocusIn>", show, add="+")

    for _w in (reset_entry, reset_estimate_btn, limit_check, button, quota_button,
               stop_button, help_button, remove_button, update_button):
        tip_on(_w)
        for _ev in ("<Leave>", "<FocusOut>", "<ButtonPress>", "<KeyPress>"):
            _w.bind(_ev, hide_tip, add="+")

    def show_help():
        # A window of its own rather than a message box: those cut long text.
        win = tk.Toplevel(root)
        win.title("How claude-continue works")
        win.configure(background=palette["bg"])
        win.transient(root)
        body = ttk.Frame(win, style="App.TFrame", padding=24)
        body.pack(fill="both", expand=True)
        # Close is packed first, at the bottom, outside the text: the text scrolls
        # when the screen is too short for it, the way out stays (Escape too)
        close = ttk.Button(body, text="Close", style="Secondary.TButton",
                           command=win.destroy)
        close.pack(side="bottom", anchor="w", pady=(16, 0))
        frame = ttk.Frame(body, style="App.TFrame")
        frame.pack(fill="both", expand=True)
        body_font = fonts["body"]
        text = tk.Text(frame, wrap="word", width=max(20, px(440) // body_font.measure("0")),
                       height=1, relief="flat", borderwidth=0, padx=0, pady=0,
                       background=palette["bg"], foreground=palette["text"],
                       font=body_font, cursor="arrow", takefocus=1,
                       highlightthickness=px(2), highlightcolor=palette["text"],
                       highlightbackground=palette["bg"])
        text.insert("1.0", how_it_works(app_cfg, limit_state["on"]))
        text.mark_set("insert", "1.0")  # the view starts at the top, not the end
        text.config(state="disabled")  # read-only; PageUp/PageDown and arrows scroll it
        text.pack(side="left", fill="both", expand=True)

        def scroll(lines):
            text.yview_scroll(lines, "units")
            return "break"  # a line at a time, not a hidden caret jumping

        def back_to_close(_e=None):
            close.focus_set()
            return "break"  # Text's class binding swallows Shift-Tab

        text.bind("<Up>", lambda _e: scroll(-1))
        text.bind("<Down>", lambda _e: scroll(1))
        text.bind("<Shift-Tab>", back_to_close)
        # Sized to the work area (as the main window is), and placed at its top, so
        # Close never sits under the task bar or below the screen
        area = work_area((root.winfo_x(), root.winfo_y()), _BASE_SIZE[0])
        lines = wrapped_lines(how_it_works(app_cfg, limit_state["on"]),
                              int(text.cget("width")) * body_font.measure("0"),
                              body_font.measure)
        rows, scrolls = help_text_height(lines + 1, area[3] - area[1],  # a spare row
                                         body_font.metrics("linespace"), px(200))
        text.config(height=rows)
        if scrolls:
            bar = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
            bar.pack(side="right", fill="y")
            text.config(yscrollcommand=bar.set)
        win.update_idletasks()  # its width, scroll bar included, before placing it
        win.geometry("+%d+%d" % (help_window_x(root.winfo_x(), win.winfo_reqwidth(), area),
                                 area[1]))
        win.bind("<Escape>", lambda _e: win.destroy())
        close.focus_set()

    help_button.config(command=show_help)

    # Window layout, top to bottom: (widget, space above, fills the width).
    outer.columnconfigure(0, weight=1)
    # Takes the spare height, so the footer sits at the bottom edge.
    spacer = ttk.Frame(outer, style="App.TFrame", height=0)
    rows: tuple[tuple[Any, int, bool], ...] = ((header, 0, True), (caption, 16, True), (time_row, 4, True),
            (reset_hint, 4, True), (limit_frame, 16, True), (limit_hint, 4, True),
            (action_cell, 16, True), (note, 8, True), (card, 24, True),
            (quota_button, 16, False), (spacer, 0, True), (update_status, 16, True),
            (footer, 8, True))
    rows = tuple((widget, px(above), fills) for widget, above, fills in rows)
    for index, (widget, above, fills) in enumerate(rows):
        widget.grid(row=index, column=0, sticky="new" if fills else "nw", pady=(above, 0))
    # What gives way, in this order, when the window is too short for everything (a
    # small screen, a manual resize). Controls aren't listed, so they never do,
    # however long a message gets. The state line is the last resort: the action
    # cell still says whether a watch is running.
    row_of = {widget: (index, above) for index, (widget, above, _) in enumerate(rows)}

    def giving_order():
        order = [card, update_status, caption, limit_hint, reset_hint, note, header]
        if override["bad"]:
            # It says why the start button refuses to act, so nothing outranks it.
            order.remove(reset_hint)
            order.append(reset_hint)
        return [(widget,) + row_of[widget] for widget in order]

    # Spacing that belongs to no text, so it outlives them all: above the controls, and
    # the window's own top and bottom padding. Tightened only when nothing else is left.
    text_rows = [row_of[widget][0] for widget, _, _ in giving_order()]
    fixed_rows = [(widget, above) for index, (widget, above, _) in enumerate(rows)
                  if index not in text_rows]
    full_gaps = [above for _, above in fixed_rows] + [pad[1], pad[3]]
    spacing: dict[str, Any] = {"gaps": full_gaps}

    def share_height(_event=None):
        # Grid takes missing height from rows in proportion to their weight, so a
        # weight equal to the pixels a row should lose makes it lose exactly that.
        # (Fixed weights don't do it: Tk doesn't reliably empty one row before the
        # next.) Spare height goes to the sessions card's row, which keeps the
        # controls together at the top.
        giving = giving_order()
        # An empty text takes no room at all, its gap included.
        for widget, _, _ in giving:
            empty = isinstance(widget, ttk.Label) and not str(widget.cget("text"))
            if empty and widget.winfo_manager():
                widget.grid_remove()
            elif not empty and not widget.winfo_manager():
                widget.grid()
        heights = [widget.winfo_reqheight() + above if widget.winfo_manager() else 0
                   for widget, _, above in giving]
        # Summed from full spacing rather than read off `outer`, whose request already
        # reflects any tightening done below and would make it flip back and forth.
        full = sum(heights) + sum(widget.winfo_reqheight() for widget, _ in fixed_rows)
        deficit = full + sum(full_gaps) - outer.winfo_height()
        weights = height_to_give(heights, deficit)
        gaps = shrink_gaps(full_gaps, deficit - sum(weights))
        if gaps != spacing["gaps"]:
            spacing["gaps"] = gaps
            for (widget, _), gap in zip(fixed_rows, gaps):
                widget.grid_configure(pady=(gap, 0))
            outer.configure(padding=(pad[0], gaps[-2], pad[2], gaps[-1]))
        outer.rowconfigure(row_of[spacer][0], weight=1 if deficit <= 0 else 0)
        for (_, index, _), weight in zip(giving, weights):
            outer.rowconfigure(index, weight=weight)

    outer.bind("<Configure>", share_height)

    # Refreshes keep running inside an open dialog's event loop, and on X11 a second
    # dialog REPLACES the first. So count what is open, and let anything that isn't a
    # direct answer to a click wait its turn.
    dialogs = {"open": 0}
    # Tk's own dialogs (X11) wrap at three inches, which turns a long message into a
    # column taller than a short screen. Native ones ignore this.
    root.option_add("*Dialog.msg.wrapLength", min(800, root.winfo_screenwidth() * 3 // 5))

    def moment():
        # Now, or the moment of the Start press being read: settling, committing and
        # using up a typed time all see one clock during a press (a fall-back night's
        # 01:30 can't be the first at one step and the second at the next).
        return press["now"] or datetime.now(timezone.utc)

    def dialog(show, title, text, **options):
        press["now"] = None  # a modal dialog runs ticks: they read the real clock
        shown, cut = dialog_text(text)
        if cut:
            controller.record("%s: %s" % (title, text))  # all of it, on disk
        dialogs["open"] += 1
        try:
            return show(title, shown, parent=root, **options)
        finally:
            dialogs["open"] -= 1

    def show_notice(title, text):
        if dialogs["open"]:
            root.after(500, show_notice, title, text)
        else:
            dialog(messagebox.showwarning, title, text)

    def in_full_view(label):
        root.update_idletasks()
        share_height()
        root.update_idletasks()
        return (label.winfo_ismapped() and label.winfo_height() >= label.winfo_reqheight()
                and label.winfo_width() >= label.winfo_reqwidth())

    def tell_if_hidden(label, title, text):
        # Texts give way when the window is short and long ones are cut, so a label
        # alone can't be trusted to deliver the outcome of something the user did.
        # Call after painting ``label``: opens a dialog unless all of it is in view.
        if is_shortened(text) or not in_full_view(label):
            show_notice(title, str(text))

    if stale_warning:
        # defer so the main window paints first, then surface the one-line warning
        root.after(200, show_notice, "Update incomplete", stale_warning)

    def poll_ccusage():
        if poll["busy"]:
            return
        poll["busy"] = True

        def work():
            try:
                hand_over(poll, ccusage.get_active_block)
            finally:
                poll["busy"] = False

        threading.Thread(target=work, daemon=True).start()

    def poll_sessions():
        if poll["sessions_busy"]:
            return
        poll["sessions_busy"] = True

        def work():
            try:
                if app_cfg.tmux:  # terminal-agnostic; works on any platform
                    poll["sessions"] = tmux.list_sessions(
                        app_cfg.filter, session=app_cfg.session,
                        all_sessions=app_cfg.all_sessions,
                        busy_pattern=app_cfg.tmux_busy_pattern, timeout=float(app_cfg.timeout),
                    )
                    poll["sessions_note"] = ""
                elif osenv.is_macos():
                    poll["sessions"] = iterm.list_sessions(
                        app_cfg.filter, session=app_cfg.session,
                        all_sessions=app_cfg.all_sessions, timeout=float(app_cfg.timeout),
                    )
                    poll["sessions_note"] = ""
                elif win_instances_mode(app_cfg):  # native Windows: list Claude processes
                    found = winterm.list_claude_instances(timeout=float(app_cfg.timeout))
                    # Read each session's limit state in the SAME poll, so the panel
                    # reports what the gate will actually do rather than promising a
                    # resume it would decline. Bounded tail reads; no subprocess.
                    # Published BEFORE the instances (the UI thread reads both between
                    # these two assignments): states-then-sessions can only leave a
                    # row briefly unmatched, whereas the other order would pair new
                    # rows with a stale answer.
                    poll["states"] = ({inst[2]: limits.state_for_cwd(inst[2])
                                       for inst in found if len(inst) > 2 and inst[2]}
                                      if limit_state["on"] else None)
                    poll["sessions"] = found
                    poll["sessions_note"] = ""
                else:
                    poll["sessions"] = None
                    # WSL keystroke / Linux / headless --exec: no listable processes
                    # here (WSL's Claude is a Linux process Win32_Process can't see).
                    poll["sessions_note"] = SESSIONS_NOT_LISTED
            except Exception as e:  # noqa: BLE001
                poll["sessions"] = None
                if app_cfg.tmux:
                    src = "tmux"
                elif win_instances_mode(app_cfg):
                    src = "instance list"
                else:
                    src = "iTerm2"
                poll["sessions_note"] = "%s query failed: %s" % (src, str(e)[:50])
            finally:
                poll["sessions_busy"] = False

        threading.Thread(target=work, daemon=True).start()

    # When the primary button and the watch panel last swapped (a press that soon
    # after is ignored, see swap_settled), and whether the time shown is due now.
    action_place = {"swapped": float("-inf"), "due": False}

    def paint_idle_note():
        # The line under the main button while idle. A watch's error, when there is
        # one, is painted by refresh and kept, except that Remove running says so
        # over it (idle_line).
        if controller.is_watching() or controller.is_stopping():
            return  # (painted by refresh)
        kind = idle_line(idle_note_kind(upd["phase"], rem["phase"]),
                         error=bool(controller.error))
        if kind is None:
            return
        if kind == "removing":
            note.configure(text=NOTE_REMOVING, foreground=_NOTE_WARN)
        elif kind == "updating":
            note.configure(text=NOTE_UPDATING, foreground=_NOTE_WARN)  # DECISION U3
        else:
            note.configure(text=NOTE_NOW if action_place["due"] else NOTE_IDLE,
                           foreground=palette["muted"])

    def render_action(watching, stopping, time_text, due=False):
        # Idle: the primary button, named after what it does. Watching: in its place,
        # the state, the fire time and Stop watching.
        focus = str(root.tk.call("focus"))
        if watching or stopping:
            if button.winfo_manager():
                action_place["swapped"] = time.monotonic()
            button.pack_forget()
            panel_text.config(text=watch_panel_text(quota=watch_mode["quota"],
                                                    time_text=time_text, stopping=stopping))
            stop_button.config(text="Stopping…" if stopping else STOP_LABEL,
                               state="disabled" if stopping else "normal")
            action_place["due"] = False
            if not watch_panel.winfo_manager():
                watch_panel.pack(fill="x")
                if focus in ("", ".", str(root), str(button), str(quota_button)):
                    # the keyboard lands on what is there now
                    {"stop": stop_button, "field": reset_entry}[focus_after_swap(True)].focus_set()
            quota_button.config(state="disabled")
        else:
            if watch_panel.winfo_manager():
                action_place["swapped"] = time.monotonic()
            watch_panel.pack_forget()
            # Refuses to start on a time that isn't one; the error beside the field
            # says why, and the keyboard goes back there. Nor while an update installs
            # (DECISION U3), which the note under the button says.
            startable = can_start_watch(upd["phase"], rem["phase"])
            action_place["due"] = due
            paint_idle_note()
            button.config(text=primary_label(time_text, due=due),
                          state="normal" if startable and not override["bad"] else "disabled")
            if not button.winfo_manager():
                button.pack(fill="x")
                if focus == str(stop_button):
                    {"stop": stop_button, "field": reset_entry}[focus_after_swap(False)].focus_set()
            quota_button.config(state="normal" if startable else "disabled")

    def take_estimate():
        # Apply what the poll thread handed over. A time being typed is the user's
        # clock time: read it again against the new estimate, so the countdown and
        # the main button follow the field, not a correction of the old estimate.
        if recommit_on_estimate(apply_poll(poll), being_edited(), override["bad"],
                                override["clock"] is not None):
            commit_reset_time()
            return True
        return False

    def being_edited():
        # The cursor in the field with something typed: focus alone (as after
        # Stop) is not an edit (field_follows).
        return not field_follows(str(root.tk.call("focus")) == str(reset_entry),
                                 reset_entry.get(), override.get("painted_text"),
                                 override.get("edited", False))

    def note_edit(_e=None):
        if reset_entry.get() != override.get("painted_text"):
            override["edited"] = True

    def render_reset_field():
        # Repaint the fire time from the live estimate + current correction. The hint
        # is skipped only while an invalid value is pending: the red error stays up
        # until the user fixes or clears it.
        watching = controller.is_watching() or controller.is_stopping()
        if not watching:
            expire_typed_time()
        if not watching:
            # An estimate has arrived for a time typed before it: measure it now.
            pending = override["clock"]
            far = too_far_to_settle(poll["reset_at"], pending, moment(), override["clock_at"])
            override["offset"], override["clock"], override["entered"] = settle_field(
                poll["reset_at"], override["offset"], override["clock"], override["entered"],
                now=moment(), clock_at=override["clock_at"])
            editing = being_edited()
            if recheck_field(pending, override["clock"], focused=editing, dropped=far):
                typed = dropped_field_text(pending, far=far, editing=editing,
                                           bad=override["bad"], current=reset_entry.get())
                if typed is not None:
                    reset_entry.config(state="normal")  # an Entry must be enabled to edit it
                    reset_entry.delete(0, "end")
                    reset_entry.insert(0, typed)
                commit_reset_time()  # repaints, or shows why the time can't be taken
                if not override["bad"]:
                    shown = fire_view(poll["reset_at"], override["offset"],
                                      clock=override["clock"], source=poll["source"])[0]
                    text = settled_field_text(reset_entry.get(), shown)
                    if text is not None:
                        # The time in use isn't the one typed (03:30 in the hour the
                        # clocks skip runs at 04:30): say so where it was typed.
                        reset_entry.delete(0, "end")
                        reset_entry.insert(0, text)
                        render_reset_field()
                return
        now = moment()  # one instant for the countdown and the check
        # One read of the estimate (applied on this thread, apply_poll): what is painted is
        # what is recorded as painted.
        raw = poll["reset_at"]
        entry_text, left, hint_text = fire_view(
            raw, watch_mode["offset"] if watching else override["offset"],
            now=now,
            watching=watching, quota=watch_mode["quota"],
            clock=watch_mode["clock"] if watching else override["clock"],
            source=poll["source"], armed=controller.next_fire if watching else None,
            clock_at=watch_mode["clock_at"] if watching else None,
            typed_armed=controller.typed_fire() if watching else None)
        # Asked of Tcl, not root.focus_get(): that raises KeyError while one of Tk's own
        # dialogs (X11 draws them as Tcl widgets) has the focus, and an exception here
        # ends the refresh loop for good.
        focused = str(root.tk.call("focus")) == str(reset_entry)
        if not override["bad"]:
            reset_hint.configure(text=hint_text, foreground=palette["muted"])
        time_left.configure(text="" if override["bad"] else left)
        # The entry TEXT is what must not move under the user: retyping it mid-edit
        # would stomp a half-typed time. A field with the cursor in it but the text
        # last painted is not being edited: it follows the estimate, or Start
        # would read its old time as one typed.
        if field_follows(focused, reset_entry.get(), override.get("painted_text"),
                         override.get("edited", False)) and not override["bad"]:
            override["painted_raw"] = raw  # what the field shows is from
            if reset_entry.get() != entry_text:
                cursor = reset_entry.index("insert")  # kept where it was, as far as it goes
                reset_entry.config(state="normal")  # an Entry must be enabled to edit it
                reset_entry.delete(0, "end")
                reset_entry.insert(0, entry_text)
                reset_entry.icursor(min(cursor, len(entry_text)))
            override["painted_text"] = entry_text
            override["edited"] = False
        # Locked only while a watch runs (settings apply at start) — see
        # reset_controls_state. The lock applies with the cursor in the field too,
        # because clicking a button doesn't reliably move focus off a ttk.Entry.
        paint_field_controls(watching)
        if not watching and not override["bad"]:
            # A time typed against the estimate, not yet in force, has come: Start
            # would refuse it ("That time has passed"), so say so now, not on the
            # press. Decided, not committed: nothing here calls back into this render.
            moved, error = refusal_on_tick(raw, entry_text, left,
                                           override["offset"], override["entered"], now)
            if error is not None:
                override["bad"] = True
                show_field_error(error)
                return
            if moved != override["offset"]:
                # Its next reading, still ahead (so this repaint can't move it again):
                # taken as Start would take it.
                override["offset"] = moved
                render_reset_field()
                return
        render_action(watching, controller.is_stopping(),
                      entry_text if left and not override["bad"] else "",
                      due=due_in_force(left, bad=override["bad"],
                                       in_force=override["offset"] == override["entered"]))

    def expire_typed_time():
        # A time typed with no estimate whose moment has passed (a watch stopped
        # before it, started again after): kept, the loop would read it as the same
        # time tomorrow. Gone, as the loop drops it at its moment (typed_time_fate).
        # One moment for a whole Start press (moment()): its checks can't disagree
        # about whether the minute has passed.
        fate = typed_time_fate(override["bad"], override["clock"], override["clock_at"],
                               moment(), focused=being_edited())
        if fate == "keep":
            return fate
        override["offset"], override["clock"], override["entered"] = 0, None, 0
        override["clock_at"] = None
        if fate == "refuse":
            override["bad"] = True
            show_field_error(HINT_PAST_TIME)
        return fate

    def paint_field_controls(watching):
        entry_enabled, btn_enabled = reset_controls_state(
            watching=watching, offset=override["offset"], pending=override["clock"] is not None,
            bad=override["bad"], estimate=poll["reset_at"] is not None)
        change = entry_state_change(reset_entry.cget("state"), entry_enabled)
        if change:
            reset_entry.config(state=change)
        reset_estimate_btn.config(state="normal" if btn_enabled else "disabled")
        # Shown only when there is something to go back from.
        if btn_enabled and not reset_estimate_btn.winfo_manager():
            reset_estimate_btn.pack(side="right", before=time_left)
        elif not btn_enabled and reset_estimate_btn.winfo_manager():
            if str(root.tk.call("focus")) == str(reset_estimate_btn):
                reset_entry.focus_set()  # don't strand the keyboard on a hidden control
            reset_estimate_btn.pack_forget()

    def show_field_error(error):
        hide_tip()  # it sits where the error goes
        # The way back appears with the error, not a tick later.
        paint_field_controls(controller.is_watching() or controller.is_stopping())
        reset_hint.configure(text=error, foreground=_NOTE_WARN)
        time_left.configure(text="")
        render_action(False, False, "")
        share_height()  # this hint just became the most important text

    def commit_reset_time(*_):
        # Resolve the typed time via the pure reset_commit_state. Invalid input flags
        # "bad" (the red error survives the next refresh); a valid value OR an emptied
        # field clears it, so clearing after a typo un-blocks the start button.
        if controller.is_watching() or controller.is_stopping():
            return  # settings are locked while watching; ignore a stray late commit
        offset, clock, error = reset_commit_state(poll["reset_at"], reset_entry.get(),
                                                  override["offset"], override["clock"],
                                                  now=moment(),
                                                  in_force=override["entered"])
        if error is None and clock is not None:
            (offset, clock, override["clock_at"], error,
             override["entered"]) = commit_typed(
                offset, clock, override["clock"], override["clock_at"],
                moment(), override["entered"])
        elif error is None:
            override["clock_at"] = None
        override["offset"], override["clock"] = offset, clock
        override["bad"] = error is not None
        if error is not None:
            show_field_error(error)
        else:
            render_reset_field()

    def use_estimate():
        override["entered"] = field_anchor("estimate", 0, override["entered"])
        override["offset"] = 0
        override["clock"] = None
        override["bad"] = False
        # Put the estimate in the field before focus leaves it: its FocusOut commits
        # what the field holds, and the old text would bring the old time back (and
        # the start button commits the field too).
        reset_entry.config(state="normal")
        reset_entry.delete(0, "end")
        reset_entry.insert(0, fire_view(poll["reset_at"], 0, source=poll["source"])[0])
        root.focus_set()
        render_reset_field()

    def commit_on_return(_e):
        commit_reset_time()
        if not override["bad"]:
            override["entered"] = field_anchor("return", override["offset"],
                                               override["entered"])
            root.focus_set()  # leave the field so render repaints the canonical hint
        return "break"        # don't ring the bell / insert a newline

    reset_entry.bind("<Return>", commit_on_return)
    reset_entry.bind("<FocusOut>", commit_reset_time)
    # Checked as it is typed: the error, the countdown and the button's time follow
    # the field, not the last time it was left.
    reset_entry.bind("<KeyRelease>", note_edit)  # before the commit reads it
    reset_entry.bind("<KeyRelease>", commit_reset_time, add="+")
    reset_estimate_btn.config(command=use_estimate)

    def work_area(pos, width):
        area = _windows_work_area(root.winfo_id()) if osenv.is_windows() else None
        return area or fallback_area(
            pos, width, (root.winfo_screenwidth(), root.winfo_screenheight()))

    def window_chrome():
        # What the title bar and borders add to the content size. Window must be shown.
        border = max(0, root.winfo_rootx() - root.winfo_x())
        title_bar = root.winfo_rooty() - root.winfo_y()
        if title_bar <= 0:
            # Not reported yet (some X11 window managers lag). Taking that as "none"
            # would let the window grow into the room its title bar is about to need.
            return _HIDDEN_CHROME
        return 2 * border, title_bar + border

    def fit_to_content():
        # Keep the window big enough for its content, whatever made that grow (more
        # instances, a wrapped warning). The decision is in fitted_geometry.
        root.update_idletasks()
        share_height()  # the texts may have changed height without the window doing so
        if root.state() != "normal":
            return  # hidden, minimised or maximised: its size isn't ours to set now
        need = (root.winfo_reqwidth(), root.winfo_reqheight())
        size = (root.winfo_width(), root.winfo_height())
        pos = (root.winfo_x(), root.winfo_y())
        area = work_area(pos, size[0])
        if layout["capped"] not in (None, (area[2] - area[0], area[3] - area[1])):
            layout["seen"] = None  # cut to a screen it has since left: start over
        seen = layout["seen"]
        if seen is not None and need[0] <= seen[0] and need[1] <= seen[1]:
            return  # the usual case on every refresh: nothing new to make room for
        chrome = window_chrome()
        geometry = fitted_geometry(need, seen, size, pos, area, chrome)
        layout["capped"] = capped_in(need, area, chrome)
        layout["seen"] = need if seen is None else (max(need[0], seen[0]), max(need[1], seen[1]))
        if geometry is not None:
            root.geometry("%dx%d+%d+%d" % geometry)

    def refresh():
        take_estimate()  # the one the poll thread handed over, if any
        watching, stopping = controller.is_watching(), controller.is_stopping()
        settled = controller.take_settled_offset()
        if settled is not None:
            # The loop turned a typed time into a correction: show it, and keep it for
            # the next start, as the loop does.
            override["offset"], override["clock"] = settled, None
            override["entered"] = field_anchor("settled", settled, override["entered"])
            watch_mode["offset"], watch_mode["clock"] = settled, None
            watch_mode["clock_at"] = None
        status.config(text=status_text(watching=watching, stopping=stopping,
                                       error=bool(controller.error)))
        # Remove running says so on the line under the buttons, over a watch's error
        # and while the watch it stopped winds down; the error is told once it shows.
        removing = idle_note_kind(upd["phase"], rem["phase"]) == "removing"
        line = stopped_note(error=bool(controller.error), removing=removing)
        if controller.error:
            set_dot(palette["error"])
            if line == "removing":
                note.configure(text=NOTE_REMOVING, foreground=_NOTE_WARN)
            else:
                note.configure(text=short_message(controller.error), foreground=_NOTE_WARN)
                if tell_error_now(line, layout["told"], controller.error):
                    layout["told"] = controller.error  # once per failure, not every second
                    # after(): a dialog opened right here would hold up this refresh loop
                    root.after(0, tell_if_hidden, note, "Watch stopped", controller.error)
        elif stopping:
            set_dot(palette["stopping"])
            note.configure(text=NOTE_REMOVING if line == "removing" else "",
                           foreground=_NOTE_WARN if line == "removing" else palette["muted"])
        elif watching:
            set_dot(palette["watching"])
            text, color = watching_note(controller.last_warning, controller.last_fired, controller.fires)
            note.configure(text=short_message(text), foreground=color or palette["muted"])
        else:
            set_dot(palette["idle"])
            paint_idle_note()
        if win_instances_mode(app_cfg):
            live = should_annotate_continue(watching, watch_mode["quota"], app_cfg.keystroke_all)
            render_panel(instance_rows(
                poll["sessions"], poll["sessions_note"], watching=live,
                skip_dirs=app_cfg.skip_dirs, states=poll["states"]))
        else:
            # iTerm2 / tmux: same rows, no limit state to colour by (the gate reads
            # transcripts per working directory, which only the Windows lister reports).
            live = watching and not watch_mode["quota"]
            render_panel([(line, None) for line in format_sessions(
                poll["sessions"], poll["sessions_note"], watching=live,
                cfg=app_cfg).split("\n")])
        render_reset_field()
        render_limit_mode()
        fit_to_content()  # last, so it measures the text painted above
        warning = controller.last_warning if watching and not stopping else None
        if warning is None:
            layout["warned"] = False
        elif not layout["warned"] and not in_full_view(note):
            # One dialog per run of failures (a fire that works clears it), not one per
            # retry. Being cut short is no reason for one: gui.log has the full text.
            layout["warned"] = True
            root.after(0, show_notice, "Watch warning", warning[1])
        root.after(1000, refresh)

    def start_watch(quota):
        press["now"] = datetime.now(timezone.utc)
        try:
            start_watch_at(quota)
        finally:
            press["now"] = None

    def refuse_start(fate):
        # A typed time used up at this press: nothing starts.
        why = start_blocked_by(fate)
        if why is None:
            return False
        if override["bad"]:
            why = "field"  # behind an entry with an error, the error is the reason
        render_reset_field()
        if why == "passed":
            dialog(messagebox.showinfo, "The time has passed",
                   "The time shown has passed. Check the time, then start again.")
        else:
            reset_entry.focus_set()  # back to the field that needs fixing
            tell_if_hidden(reset_hint, "Continue at", reset_hint.cget("text"))
        return True

    def start_watch_at(quota):
        if controller.is_watching() or controller.is_stopping() or rem["phase"] != "idle":
            return  # (nor while Remove runs: it deletes what a watch would use)
        if not can_start_watch(upd["phase"]):
            return  # DECISION U3: the app restarts when this update lands
        def moved_under(raw):
            edited = field_edited(str(root.tk.call("focus")) == str(reset_entry),
                                  reset_entry.get(), override.get("painted_text"),
                                  bad=override["bad"], edited=override.get("edited", False))
            if not estimate_moved_under(edited, override.get("painted_raw", raw), raw):
                return False
            render_reset_field()
            dialog(messagebox.showinfo, "The time changed",
                   "The estimate changed as you pressed. Check the time, then start again.")
            return True

        # An estimate handed over since the last tick is taken now: the field and
        # the button showed the old one, so a changed one asks for another press.
        # (It can't change during this press: the poll thread hands it over, and
        # the UI thread applies it, apply_poll.)
        # A typed time that has passed is used up first: a commit against a new
        # estimate would read its text afresh and keep it.
        if refuse_start(expire_typed_time()):
            return
        take_estimate()
        if moved_under(poll["reset_at"]):
            return
        # Commit whatever is currently typed in the "Fire at" field FIRST. The offset
        # is otherwise only updated on the entry's <Return>/<FocusOut>, and clicking a
        # button doesn't reliably move focus off a ttk.Entry — so a user who edits the
        # time and clicks the button (without tabbing/Enter) would start on the OLD
        # value. Re-parsing here makes the latest typed time always take effect.
        # (A pending time that had passed was used up above.) The field is repainted
        # as the tick would, then read back; a time it names that has passed at this
        # press's moment is used up too, and nothing starts.
        render_reset_field()
        commit_reset_time()
        if refuse_start(expire_typed_time()):
            return
        if override["bad"]:
            # Invalid time typed: don't start on a stale value, and say why.
            reset_entry.focus_set()  # back to the field that needs fixing
            tell_if_hidden(reset_hint, "Continue at", reset_hint.cget("text"))
            return
        # Then take focus OFF the field. A ttk.Entry keeps keyboard focus even after
        # being disabled, so a click into the field followed by a click on Start left
        # the cursor there for the whole watch: the entry never repainted (the hint
        # above it would say 21:15 while the box still read 17:42), and the eventual
        # FocusOut long after would commit that stale text against a NEW estimate,
        # installing a correction of hours the user never chose. (Left where it is on
        # the invalid path above, so the cursor stays in the field that needs fixing.)
        root.focus_set()
        # "Start quota" must open a window even if exec_cmd is configured (exec
        # otherwise wins in action.perform); "Continue terminals" keeps exec_cmd.
        # reset_offset applies the user's reset-time correction to both buttons, and
        # require_limit carries the live switch (not app_cfg's start-up value, which
        # would ignore a toggle made since the window opened).
        cfg = (replace(app_cfg, start_window=True, exec_cmd=None, reset_offset=override["offset"])
               if quota else
               replace(app_cfg, start_window=False, reset_offset=override["offset"],
                       require_limit=limit_state["on"]))
        try:
            from . import action
            action.perform(cfg, dry_run=True)  # validate up front; fail clearly
        except ActionError as e:
            note.configure(text=short_message(e), foreground=_NOTE_WARN)
            # Always a dialog: the next refresh repaints the note within a second.
            dialog(messagebox.showerror, "Couldn't start", str(e))
            return
        watch_mode["quota"] = quota
        watch_mode["offset"] = override["offset"]  # snapshot the offset the worker runs with
        watch_mode["clock"] = override["clock"]
        watch_mode["clock_at"] = override["clock_at"] if override["clock"] else None
        layout["told"], layout["warned"] = None, False  # the same failure twice is news
        # A time typed with no estimate yet: the loop measures it against the first
        # window it sees (watch.run's fire_clock).
        override["entered"] = field_anchor("start", override["offset"], override["entered"])
        controller.start(cfg, fire_clock=override["clock"],
                         fire_at=override["clock_at"] if override["clock"] else None,
                         not_before=shown_time(poll["reset_at"], override["offset"],
                                               override["clock"]))
        render_limit_mode()  # lock the switch now: a toggle after Start wouldn't apply
        render_reset_field()  # lock the field NOW, not on the next refresh tick (~1s later)
        poll_ccusage()

    commands = watch_commands(
        controller, watch_mode, start_watch,
        ready=lambda: swap_settled(action_place["swapped"],
                                   press_moment(action_place.pop("pressed", None),
                                                time.monotonic())),
        repaint=lambda: render_reset_field())
    for widget, key in ((button, "primary"), (quota_button, "quota"), (stop_button, "stop")):
        widget.config(command=commands[key])
    def note_press(_e=None):
        # Tk runs only the most specific sequence of a tag: this one replaces the
        # tooltip's <ButtonPress> on these buttons, so it hides the tip too.
        hide_tip()
        action_place["pressed"] = time.monotonic()

    for widget in (button, quota_button):
        widget.bind("<ButtonPress-1>", note_press, add="+")

    def check_for_update(auto=False):
        if not begin_update_check(upd, auto=auto, now=time.monotonic()):
            return

        def work():
            try:
                upd["info"] = update.check()
            except Exception as e:  # noqa: BLE001 - check() shouldn't raise, but never wedge the UI
                upd["info"] = update.UpdateInfo(__version__, None, False, None, None, error=str(e))
            upd["phase"] = "checked"

        threading.Thread(target=work, daemon=True).start()

    def _start_apply(info):
        if not begin_apply(upd, info, update.preflight):
            return

        def work():
            try:
                update.apply_update(info)
                upd["phase"] = "done"
            except Exception as e:  # noqa: BLE001 - surfaced in the UI
                upd["error"] = str(e)
                upd["phase"] = "error"

        threading.Thread(target=work, daemon=True).start()

    def remove_app():
        if rem["phase"] == "removing":
            return
        if not dialog(
            messagebox.askyesno,
            "Remove claude-continue",
            "Remove claude-continue completely?\n\n"
            "This stops watching, removes the background agent, deletes your "
            "settings and logs, and deletes the app itself.\n\nThis cannot be undone.",
            icon="warning",
        ):
            return
        controller.request_stop()
        rem["phase"] = "removing"

        def work():
            try:
                from . import selfremove
                # Off the UI thread: let the watch end (it logs to the settings
                # folder), then let go of the log file, or Windows keeps the folder.
                refused = stop_before_remove(controller)
                if refused:
                    rem["error"] = refused
                    rem["phase"] = "error"
                    return
                errs = []
                summary = selfremove.remove(
                    purge_config=True,
                    logger=lambda *a: errs.append(a[0] % a[1:] if len(a) > 1 else a[0]),
                )
                # Frozen but the bundle wasn't actually scheduled for deletion
                # (couldn't locate it, or the helper failed to spawn): config and
                # the agent are gone but the app survives — surface that, don't
                # report a clean "done" and quit.
                phase, error = remove_outcome(summary, errs)
                if phase == "error":
                    controller.reopen_log()  # the window stays: keep its trail
                rem["error"] = error  # before the phase the poll acts on
                rem["phase"] = phase
            except Exception as e:  # noqa: BLE001 - surfaced in the UI
                controller.reopen_log()
                rem["error"] = str(e)
                rem["phase"] = "error"

        threading.Thread(target=work, daemon=True).start()

    remove_button.config(command=remove_app)

    def update_poll():
        # main-thread state machine: workers only mutate `upd`/`rem`; the dialogs
        # and quit all happen here so Tk is only touched on this thread.
        if rem["phase"] == "removing":
            update_status.configure(text="removing…", foreground=_NOTE_WARN)
            remove_button.config(state="disabled")
            update_button.config(state="disabled")
            root.after(500, update_poll)
            return
        if rem["phase"] == "done":
            # config/agent already gone; the detached helper deletes the bundle
            # once we exit. Quit promptly so it can run.
            root.destroy()
            return
        if rem["phase"] == "done_warn":
            # done, with steps that failed, and no helper waiting on our exit: it
            # can wait its turn behind an open dialog (on X11 a second replaces it)
            if dialogs["open"]:
                root.after(500, update_poll)
                return
            rem["phase"] = "closing"
            dialog(messagebox.showwarning, "Removed, with problems", rem["error"])
            root.destroy()
            return
        if dialogs["open"] and (rem["phase"] == "error" or upd["phase"] in ("checked", "error")):
            root.after(500, update_poll)  # these may open a dialog; let the current one close
            return
        if rem["phase"] == "error":
            # deliver the failure via a modal so the update poll can't clobber it;
            # re-enable BOTH buttons (both were disabled during "removing").
            rem["phase"] = "idle"
            remove_button.config(state="normal")
            update_button.config(state="normal")
            dialog(messagebox.showerror, "Remove failed", rem["error"] or "removal failed")
        phase = upd["phase"]
        if phase == "checked":
            info = upd["info"]
            kind, msg = update_decision(info, frozen=update.is_frozen())
            auto = upd.get("auto", False)
            action = update_action(kind, auto=auto, watching=controller.is_watching()
                                   or controller.is_stopping())
            if action == "wait":
                upd["msg"] = UPDATE_LINE_WAITS % info.latest
                upd["phase"] = "idle"
                dialog(messagebox.showinfo, "Update waits for the watch",
                       UPDATE_WAITS_FOR_WATCH % info.latest)
            elif action == "ask":
                upd["phase"] = "prompting"
                if dialog(
                    messagebox.askyesno,
                    "Update available",
                    update_prompt_text(info, watching=controller.is_watching()
                                       or controller.is_stopping()),
                ):
                    _start_apply(info)
                else:
                    upd["msg"] = "update postponed"
                    upd["phase"] = "idle"
            else:
                # a startup auto-check (or any non-installable result) just reports
                # status + colours the button; it never pops a dialog.
                upd["msg"] = (UPDATE_LINE_READY % info.latest) if kind == "prompt" else msg
                upd["phase"] = "idle"
                if not auto and kind != "prompt":
                    update_status.config(text=short_message(msg))
                    tell_if_hidden(update_status, "Update", msg)
        elif phase == "done":
            upd["msg"] = "updated — restarting…"
            upd["phase"] = "quitting"
            controller.request_stop()
            root.after(800, root.destroy)  # the new version was already launched
        elif phase == "error":
            upd["msg"] = "update failed: %s" % (upd["error"] or "")
            upd["phase"] = "idle"
            upd["failed"] = True
            controller.record(upd["msg"])
            # Always in a dialog too: the status line is shortened and may be squeezed
            # out, and a long failure ends with the recovery steps (where the backup
            # went, the manual download link).
            dialog(messagebox.showerror, "Update failed", upd["error"] or "update failed")

        busy = upd["phase"] in ("checking", "applying", "prompting", "quitting")
        update_button.config(state="disabled" if busy else "normal")
        upd["msg"] = update_line(upd["msg"], controller.is_watching()
                                 or controller.is_stopping())
        update_status.config(text=short_message(upd["msg"]))
        # The signal is carried three ways: a colour GLYPH in the button label
        # (🟢/✓ — the only thing that reads on every platform), a foreground-only
        # ttk style swap on the button (green when installable, grey when current),
        # and the status line's colour. None until the first check completes.
        frozen = update.is_frozen()
        update_button.config(text=update_button_label(upd["info"], frozen=frozen))
        color = update_button_color(upd["info"], frozen=frozen)
        if color == _BTN_UPDATE_AVAILABLE:
            update_button.configure(style="Pos.Update.TButton")
            update_status.configure(foreground=color)
        elif color == _BTN_UP_TO_DATE:
            update_button.configure(style="Muted.Update.TButton")
            update_status.configure(foreground=color)
        else:
            update_button.configure(style="Update.TButton")
            update_status.configure(foreground=palette["muted"])
        root.update_idletasks()
        share_height()
        root.after(500, update_poll)

    update_button.config(command=check_for_update)

    def update_recheck_loop():
        check_for_update(auto=True)  # debounced; colours the button if a release appeared
        root.after(_UPDATE_RECHECK_MS, update_recheck_loop)

    # re-check when the window regains focus, so it refreshes the moment you look
    # (update check is debounced; poll_ccusage's busy-guard makes a refresh cheap).
    # The focus poll refreshes the "Fire at" estimate instantly; poll_loop keeps
    # it current between focuses.
    def on_focus_in(_e):
        check_for_update(auto=True)
        poll_ccusage()
    root.bind("<FocusIn>", on_focus_in)

    def poll_loop():
        # Poll while idle too, not just while watching: idle used to refresh only
        # on FocusIn, so the field could carry a long-dead window's reset time for
        # hours — which then blanked the instant Start was clicked (the start-time
        # poll found no active window), reading as "the time I set vanished".
        poll_ccusage()
        root.after(30000, poll_loop)

    def on_close():
        # non-blocking: the worker is a daemon thread, so it won't keep the
        # process alive; don't join on the UI thread.
        controller.request_stop()
        root.destroy()

    def sessions_loop():
        poll_sessions()
        interval = _SESSION_POLL_WATCHING_MS if controller.is_watching() else _SESSION_POLL_IDLE_MS
        root.after(interval, sessions_loop)

    root.protocol("WM_DELETE_WINDOW", on_close)
    poll_sessions()  # populate the instances panel immediately
    poll_ccusage()   # fetch the reset estimate so "Fire at" pre-fills before watching
    refresh()

    def controls_width():
        # The widest row of controls, "Use estimate" counted even while it is hidden
        # (it comes and goes with a correction), plus the window's side padding.
        extra = 0 if reset_estimate_btn.winfo_manager() else \
            reset_estimate_btn.winfo_reqwidth() + px(8)
        return max(footer.winfo_reqwidth(), time_row.winfo_reqwidth() + extra,
                   limit_frame.winfo_reqwidth()) + pad[0] + pad[2]

    def apply_opening_size(**measured):
        size, min_size = opening_size((root.winfo_reqwidth(), root.winfo_reqheight()),
                                      work_area((root.winfo_x(), root.winfo_y()), _BASE_SIZE[0]),
                                      controls_w=controls_width(), **measured)
        root.minsize(*min_size)
        root.geometry("%dx%d" % size)

    # First paint: refresh() has filled in every label, so the request is real now.
    root.update_idletasks()
    apply_opening_size()
    root.deiconify()
    root.update_idletasks()
    # Again now that the real borders and monitor are known: if they leave less room
    # than estimated, this is the one chance to shrink (fit_to_content only grows).
    apply_opening_size(chrome=window_chrome())
    fit_to_content()  # the window manager picked the position; keep the bottom on screen
    root.after(30000, poll_loop)
    root.after(_SESSION_POLL_IDLE_MS, sessions_loop)
    root.after(500, update_poll)
    root.after(900, lambda: check_for_update(auto=True))  # colour the button on launch
    root.after(_UPDATE_RECHECK_MS, update_recheck_loop)   # then re-check periodically
    root.mainloop()
