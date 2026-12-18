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

    # --- control ---
    def start(self, cfg) -> None:
        with self._lock:
            if self.is_watching():
                return
            self._stop.clear()
            self._stop_requested = False
            self._error = None
            self._last_warning = None  # a previous run's; this one has none yet
            self._next_fire = None
            thread = threading.Thread(target=self._run, args=(cfg,), daemon=True)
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
    def _run(self, cfg) -> None:
        try:
            # stop=Event.is_set + sleep=Event.wait => Stop interrupts the sleep at once
            self._runner(
                cfg,
                logger=self._logger,
                stop=self._stop.is_set,
                sleep=self._stop.wait,
                use_lock=True,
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
        armed = getattr(record, "cc_fire_at", None)
        if armed is not None:
            self._next_fire = armed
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
                    save_failed: bool = False) -> str:
    """Plain-language consequence of the limit-mode switch. Pure.

    Both modes are legitimate, so neither is described as the wrong one. What the
    hint must make unmissable is which sessions get typed into, because that is the
    whole difference and it is invisible until a reset lands hours later.

    ``save_failed`` is carried HERE rather than in the shared note line because
    ``refresh`` rewrites that line every second — a warning put there would flash
    for under a second and be gone before it could be read.
    """
    text = short_message(text, _MAX_PROMPT_CHARS)  # a whole prompt is a valid setting
    if require_limit:
        hint = ("only a session Claude has actually cut off gets “%s”. One that "
                "finished its work, or is mid-turn, is left alone." % text)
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
        return "none", "%s available — update from source with `git pull`" % info.latest
    if not info.asset_url:
        return "none", "%s available, but no build for this platform" % info.latest
    return "prompt", "%s available" % info.latest


_BTN_UPDATE_AVAILABLE = "#1a7f37"  # green: an installable update is waiting
_BTN_UP_TO_DATE = "#888888"        # gray: current / nothing to install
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
_NOTE_OK = "#2a2"


# --- visual theme -----------------------------------------------------------
# A calm, light palette with ONE warm accent (terracotta) used only for the
# primary action and the focused field. The status dot carries semantic colour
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
    "faint": "#9a948b",     # tertiary hints (Fire-at hint, update status)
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
_BASE_SIZE = (470, 600)
_MIN_SIZE = (450, 590)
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
_DOT_PX = 20  # diameter of the status indicator canvas dot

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
        "status": tkfont.Font(root=root, family=ui, size=16, weight="bold"),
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
    style.configure("Hint.TLabel", background=p["bg"], foreground=p["faint"], font=fonts["small"])
    style.configure("Note.TLabel", background=p["bg"], foreground=p["muted"], font=fonts["body"])
    style.configure("Mono.TLabel", background=p["surface"], foreground=p["text"], font=fonts["mono"])
    # checkbutton — the limit-mode switch. Explicit background/foreground because a
    # bare ttk.Checkbutton keeps the OS default panel colour and reads as a foreign
    # element dropped on the app's surface.
    style.configure("Body.TCheckbutton", background=p["bg"], foreground=p["text"],
                    font=fonts["body"], focuscolor=p["bg"])
    style.map("Body.TCheckbutton",
              background=[("active", p["bg"])],
              foreground=[("disabled", p["faint"])])
    # entry — flat field with an accent focus ring
    style.configure("TEntry", fieldbackground=p["field"], foreground=p["text"],
                    bordercolor=p["border"], lightcolor=p["border"], darkcolor=p["border"],
                    insertcolor=p["text"], relief="flat", padding=4)
    style.map("TEntry",
              bordercolor=[("focus", p["accent"]), ("disabled", p["border"])],
              lightcolor=[("focus", p["accent"])], darkcolor=[("focus", p["accent"])],
              fieldbackground=[("disabled", p["bg"])],
              foreground=[("disabled", p["faint"])])
    # primary action — the one filled accent button
    style.configure("Primary.TButton", background=p["accent"], foreground=p["accent_fg"],
                    font=fonts["button"], borderwidth=0, focuscolor=p["accent"],
                    relief="flat", padding=(16, 9))
    style.map("Primary.TButton",
              background=[("disabled", p["disabled_bg"]), ("pressed", p["accent_hi"]),
                          ("active", p["accent_hi"])],
              foreground=[("disabled", p["disabled_fg"])])
    # secondary action — outlined, quieter than primary
    style.configure("Secondary.TButton", background=p["bg"], foreground=p["sec_text"],
                    font=fonts["body"], bordercolor=p["border"], lightcolor=p["border"],
                    darkcolor=p["border"], borderwidth=1, focuscolor=p["bg"],
                    relief="solid", padding=(16, 7))
    style.map("Secondary.TButton",
              background=[("disabled", p["bg"]), ("pressed", p["sec_hi"]), ("active", p["sec_hi"])],
              foreground=[("disabled", p["disabled_fg"])])
    # update button — small outlined control; colour variants carry the signal
    style.configure("Update.TButton", background=p["bg"], foreground=p["muted"],
                    font=fonts["small"], bordercolor=p["border"], lightcolor=p["border"],
                    darkcolor=p["border"], borderwidth=1, focuscolor=p["bg"],
                    relief="solid", padding=(10, 5))
    style.map("Update.TButton",
              background=[("active", p["sec_hi"]), ("disabled", p["bg"])],
              foreground=[("disabled", p["disabled_fg"])])
    # foreground-only variants (inherit Update.TButton's box) for the up-to-date /
    # update-available signal — green when installable, grey when current.
    style.configure("Pos.Update.TButton", foreground=_BTN_UPDATE_AVAILABLE)
    style.configure("Muted.Update.TButton", foreground=_BTN_UP_TO_DATE)
    # link — flat, borderless, muted (Remove app… / use estimate)
    style.configure("Link.TButton", background=p["bg"], foreground=p["muted"],
                    font=fonts["small"], borderwidth=0, focuscolor=p["bg"],
                    relief="flat", padding=(4, 2))
    style.map("Link.TButton",
              background=[("active", p["bg"]), ("pressed", p["bg"])],
              foreground=[("active", p["accent"]), ("disabled", p["disabled_fg"])])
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


def offset_from_clock(raw_reset, hh: int, mm: int) -> int:
    """Seconds to add to the ccusage estimate ``raw_reset`` (tz-aware UTC) so firing
    lands on the local wall-clock time HH:MM the user typed in the "Fire at" field.

    Picks the HH:MM occurrence NEAREST the estimate (within ±1 day), so a late-evening
    estimate corrected to an after-midnight time resolves to "20 min later", not "23h
    earlier" — the flooring error is under an hour, so nearest is unambiguous. Pure
    and testable. Returns a signed second count (negative if the real reset is earlier
    than the estimate).

    DST-correct: each candidate is built as a NAIVE local wall-clock time and localized
    with ``.astimezone()`` (which reads the OS zone, DST and all), so a target on the
    far side of a spring-forward / fall-back seam gets the offset actually in effect at
    that wall-clock time — not the estimate's offset. (A plain ``.replace(hour=...)`` on
    the estimate would pin the wrong offset and schedule the fire up to an hour off.)"""
    naive = raw_reset.astimezone().replace(hour=hh, minute=mm, second=0, microsecond=0, tzinfo=None)
    candidates = [(naive + timedelta(days=d)).astimezone() for d in (-1, 0, 1)]
    best = min(candidates, key=lambda c: abs((c - raw_reset).total_seconds()))
    return int(round((best - raw_reset).total_seconds()))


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
        return "due now"
    if seconds < 60:
        return "in under a minute"
    hours, mins = divmod(seconds // 60, 60)
    if hours:
        return "in %dh %02dm" % (hours, mins)
    return "in %dm" % mins


def format_reset_field(raw_reset, offset_seconds: int, *, watching: bool = False,
                       quota: bool = False, now: datetime | None = None):
    """Render the GUI "Fire at" control as ``(entry_text, hint_text)``.

    ``entry_text`` is the time the watcher will actually fire (the ccusage estimate
    plus any manual correction) as local HH:MM — i.e. the time that's "locked in".
    ``hint_text`` says, in plain terms, what that time means. ``('', 'waiting…')``
    when there's no estimate yet (idle / ccusage down). Pure and testable.

    Whenever there IS a fire time, the hint carries a live countdown to it
    ("fires at 17:42 every reset · in 4h 27m"). A bare wall-clock time makes the
    reader do the subtraction against a reset that is hours away, which is the one
    thing they actually want to know: whether to wait for it or go do something else.
    ``now`` (tz-aware UTC) is injectable purely so the countdown is testable; it
    defaults to the real clock.

    ``watching`` reflects the on/off toggle: watching is the ONLY state that actually
    fires, so the hint uses the present tense ("fires at …") only then. While idle
    (toggle off) it must NOT claim active behaviour — it's a queued setting ("will
    fire …" / an editable auto-estimate). The hint also deliberately never surfaces
    the raw ccusage estimate when a manual time is set: that estimate is frequently
    wrong (it's why the user corrected it), so it just obscures the locked-in time.

    With no estimate there IS no fire time to show (a window opens on the next
    Claude message, and only then is its reset known), so the empty state must say
    what happens next — and that a manual correction is kept, not lost: the field
    going blank right after Start otherwise reads as "the time I set vanished".
    ``quota`` distinguishes what "next" means while watching with no window: a
    quota watch opens a window ITSELF right away (watch.py fires immediately when
    idle), so it must not claim to be waiting for the user; a resume watch really
    does wait for the next Claude message to open one."""
    if raw_reset is None:
        mins = int(round(offset_seconds / 60.0))
        kept = (" · your %+d min correction is kept" % mins) if mins else ""
        if watching and quota:
            return ("", "no active window — opening one now" + kept)
        if watching:
            return ("", "no active window — fires at the next reset once you use Claude" + kept)
        return ("", "waiting for an active window — opens on your next Claude message" + kept)
    # Add the offset to the UTC INSTANT, then re-localize — mirroring offset_from_clock.
    # Adding to a fixed-offset local datetime would keep the pre-seam offset and render
    # the wrong wall-clock across a DST transition (the inverse asymmetry).
    corrected = (raw_reset + timedelta(seconds=offset_seconds)).astimezone()
    entry = corrected.strftime("%H:%M")
    if now is None:
        now = datetime.now(timezone.utc)
    left = format_countdown(int((corrected - now).total_seconds()))
    if watching:
        # toggle ON: it IS firing at this (locked) time on every reset.
        return (entry, "fires at %s every reset · %s" % (entry, left))
    # toggle OFF (idle): describe the queued setting, never active firing.
    mins = int(round(offset_seconds / 60.0))
    if mins == 0:
        # on the raw ccusage guess (no manual correction) — invite an override. The
        # countdown goes early in the line so it survives a wrap on the longest hint.
        return (entry, "auto-estimated · %s — set the real time above if it fires early or late"
                % left)
    return (entry, "will fire at %s every reset when started · %s" % (entry, left))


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


def reset_commit_state(raw_reset, text: str, current_offset: int):
    """Pure decision for committing the "Fire at" field: ``(offset, error)``.

    - valid HH:MM        -> ``(new_offset, None)``
    - EMPTY / no estimate -> ``(current_offset, None)`` — a clean no-op that keeps the
      current offset AND carries NO error. Critically, an emptied field must CLEAR any
      prior invalid-input flag: a user who types a bad time and then clears the field
      has to be able to start again (the start path refuses to run while the flag is
      set). It still doesn't wipe a good correction (the offset is unchanged).
    - invalid time       -> ``(current_offset, msg)`` — keep the offset, surface ``msg``.

    The caller stores the offset and treats ``error is not None`` as the "bad" flag.
    Kept Tk-free so this (the branch the start-watch gate depends on) is unit-tested."""
    offset, error = parse_reset_input(raw_reset, text)
    if error is not None:
        return (current_offset, error)
    if offset is None:
        return (current_offset, None)
    return (offset, None)


def reset_controls_state(*, watching: bool, has_estimate: bool, offset: int):
    """``(entry_enabled, estimate_btn_enabled)`` for the "Fire at" controls. The field
    locks while a watch runs (settings apply at start) or before an estimate exists to
    correct against; the "use estimate" button is dead when already on the estimate
    (offset 0). Pure, so the lock logic is unit-testable apart from the Tk glue."""
    entry_enabled = not watching and has_estimate
    btn_enabled = not watching and offset != 0
    return (entry_enabled, btn_enabled)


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


def opening_size(need, area, chrome=_HIDDEN_CHROME):
    """The (size, minimum size) to open the window with, each a (w, h). Pure.

    The baseline or what the content needs, whichever is larger, but never more than
    ``area`` holds: a window that opens too big stays too big, since fitted_geometry
    only grows. The minimum gives way too, or it would force the size back up.

    ``chrome`` is what the title bar and borders add. It can't be measured until the
    window is shown, so it defaults to, and is never taken as less than, an estimate."""
    left, top, right, bottom = area
    room = (right - left - max(chrome[0], _HIDDEN_CHROME[0]),
            bottom - top - max(chrome[1], _HIDDEN_CHROME[1]))
    size = (min(max(_BASE_SIZE[0], need[0]), room[0]), min(max(_BASE_SIZE[1], need[1]), room[1]))
    return size, (min(_MIN_SIZE[0], room[0]), min(_MIN_SIZE[1], room[1]))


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
    poll: dict[str, Any] = {"reset_at": None, "note": "", "busy": False,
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
    # which mode the running watch is in, so the right button shows "Stop"; "offset"
    # is the correction the running worker was started with — the countdown reads this
    # snapshot (not the live field), so a mid-watch edit can't make the label lie.
    watch_mode: dict[str, Any] = {"quota": False, "offset": 0}
    # user override of the fire time: a signed second correction to ccusage's reset
    # estimate (the "Fire at" field). Seeded from config (rounded to whole minutes —
    # the field is minute-granular) so a CLI/env value pre-fills it; a junk config
    # value degrades to 0 rather than crashing the zero-config GUI at startup. "bad"
    # holds a pending invalid-input note so refresh() doesn't wipe it.
    try:
        _seed_offset = int(round(float(app_cfg.reset_offset) / 60.0)) * 60
    except (TypeError, ValueError):
        _seed_offset = 0
    override: dict[str, Any] = {"offset": _seed_offset, "bad": False}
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
    root.configure(background=palette["bg"])

    # One padded container holds everything on a 4/8/16/24 spacing grid.
    outer = ttk.Frame(root, style="App.TFrame", padding=_PADDING)
    outer.pack(fill="both", expand=True)

    # Every widget placed directly in `outer` gets its row in one table further down
    # ("Window layout"), which also decides what gives way when space runs out.
    remove_button = ttk.Button(outer, text="Remove app…", style="Link.TButton")
    update_button = ttk.Button(outer, text="⟳  Update", width=14, style="Update.TButton")
    update_status = ttk.Label(outer, text="", style="Hint.TLabel",
                              anchor="center", justify="center", wraplength=400)

    # Header: the status dot is a real filled focal element (a Canvas oval whose
    # colour tracks state), under it the status word and a one-line detail.
    header = ttk.Frame(outer, style="App.TFrame")
    dot_canvas = tk.Canvas(header, width=_DOT_PX, height=_DOT_PX, highlightthickness=0,
                           background=palette["bg"], bd=0)
    dot_canvas.pack()
    dot_item = dot_canvas.create_oval(1, 1, _DOT_PX - 1, _DOT_PX - 1,
                                      fill=palette["idle"], outline=palette["idle"])

    def set_dot(color):
        dot_canvas.itemconfig(dot_item, fill=color, outline=color)

    status = ttk.Label(header, text="Idle", style="Status.TLabel", anchor="center")
    status.pack(pady=(10, 0))
    detail = ttk.Label(header, text="press Start to watch the quota", style="Detail.TLabel",
                       anchor="center", justify="center", wraplength=400)
    detail.pack(pady=(3, 0))

    # Instances panel as its own bordered "card" on a white surface, monospaced so
    # the name … PID columns line up.
    card = ttk.Frame(outer, style="Card.TFrame", padding=12)
    # wraplength fits the widest instance row (bullet 4 + label 24 + annotation 17 +
    # "(pid 12345)" 11 ≈ 57 mono chars — format_instances caps the label at 24);
    # fit_to_content() grows the window to match on the first populated poll, so
    # the wider rows don't wrap inside the card.
    # One label PER ROW rather than one multi-line label: a Tk label carries a single
    # foreground, and the limited rows have to be painted differently from the rest
    # (instance_tone). The pool grows on demand and unused rows are grid_remove()d,
    # so the card is exactly as tall as the panel it holds.
    card.columnconfigure(0, weight=1)
    session_rows: list[Any] = []

    def session_row(i):
        while len(session_rows) <= i:
            row = ttk.Label(card, text="", style="Mono.TLabel",
                            justify="left", anchor="w", wraplength=460)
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

    explain = ttk.Label(outer, text="", style="Detail.TLabel", wraplength=400,
                        justify="center", anchor="center")

    # "Fire at" row: the reset time both buttons act on. Pre-filled with ccusage's
    # estimate; edit it when the estimate is landing wrong and the gap is reused on
    # every later window (see offset_from_clock / format_reset_field).
    reset_frame = ttk.Frame(outer, style="App.TFrame")
    ttk.Label(reset_frame, text="Fire at", style="Body.TLabel").pack(side="left")
    reset_entry = ttk.Entry(reset_frame, width=7, justify="center", font=fonts["body"])
    reset_entry.pack(side="left", padx=(8, 8))
    reset_estimate_btn = ttk.Button(reset_frame, text="use estimate", style="Link.TButton")
    reset_estimate_btn.pack(side="left")
    reset_hint = ttk.Label(outer, text="", style="Hint.TLabel", wraplength=400,
                           justify="center", anchor="center")

    # Limit-mode switch: continue ONLY the sessions Claude cut off, or every
    # terminal. This is the difference between resuming paused work and telling a
    # session that already finished to go do something else, and it is invisible
    # until a reset lands hours later — so it belongs here, next to the fire time,
    # not only behind a CLI flag. Persisted on toggle (config.save_setting): the
    # GUI is the only interface most people use, and a mode that silently reverted
    # every restart would be worse than no switch.
    limit_var = tk.BooleanVar(value=bool(app_cfg.require_limit))
    limit_frame = ttk.Frame(outer, style="App.TFrame")
    limit_check = ttk.Checkbutton(limit_frame, text=LIMIT_MODE_LABEL, variable=limit_var,
                                  style="Body.TCheckbutton")
    limit_check.pack(anchor="center")
    limit_hint = ttk.Label(outer, text="", style="Hint.TLabel", wraplength=400,
                           justify="center", anchor="center")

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
        limit_hint.config(text=limit_mode_hint(limit_state["on"], app_cfg.text,
                                               save_failed=limit_state["save_failed"]))
        watching = controller.is_watching() or controller.is_stopping()
        limit_check.config(
            state="normal" if limit_mode_enabled(watching=watching) else "disabled")

    # Primary action carries the accent weight; quota is the quieter secondary.
    button = ttk.Button(outer, text="▶  Continue terminals", style="Primary.TButton")
    quota_button = ttk.Button(outer, text="＋  Start quota", style="Secondary.TButton")
    note = ttk.Label(outer, text="", style="Note.TLabel", wraplength=400,
                     justify="center", anchor="center")
    # Window layout, top to bottom: (widget, space above, fills the width).
    outer.columnconfigure(0, weight=1)
    rows = ((header, 0, True), (card, 16, True), (explain, 16, True),
            (reset_frame, 16, False), (reset_hint, 6, True),
            (limit_frame, 14, True), (limit_hint, 4, True),
            (button, 16, True), (quota_button, 8, True), (note, 12, True),
            (update_status, 0, True), (update_button, 12, False), (remove_button, 8, False))
    for index, (widget, above, fills) in enumerate(rows):
        widget.grid(row=index, column=0, sticky="new" if fills else "n", pady=(above, 0))
    # What gives way, in this order, when the window is too short for everything (a
    # small screen, a manual resize). Controls aren't listed, so they never do,
    # however long a message gets. The header is the last resort: the buttons' own
    # labels still say whether a watch is running.
    row_of = {widget: (index, above) for index, (widget, above, _) in enumerate(rows)}

    def giving_order():
        order = [explain, card, reset_hint, limit_hint, update_status, note, header]
        if override["bad"]:
            # It says why the start buttons refuse to act, so nothing outranks it.
            order.remove(reset_hint)
            order.append(reset_hint)
        return [(widget,) + row_of[widget] for widget in order]

    # Spacing that belongs to no text, so it outlives them all: above the controls, and
    # the window's own top and bottom padding. Tightened only when nothing else is left.
    text_rows = [row_of[widget][0] for widget, _, _ in giving_order()]
    fixed_rows = [(widget, above) for index, (widget, above, _) in enumerate(rows)
                  if index not in text_rows]
    full_gaps = [above for _, above in fixed_rows] + [_PADDING[1], _PADDING[3]]
    spacing: dict[str, Any] = {"gaps": full_gaps}

    def share_height(_event=None):
        # Grid takes missing height from rows in proportion to their weight, so a
        # weight equal to the pixels a row should lose makes it lose exactly that.
        # (Fixed weights don't do it: Tk doesn't reliably empty one row before the
        # next.) Spare height goes to the explanation's row, which keeps the controls
        # at the bottom edge.
        giving = giving_order()
        heights = [widget.winfo_reqheight() + above for widget, _, above in giving]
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
            outer.configure(padding=(_PADDING[0], gaps[-2], _PADDING[2], gaps[-1]))
        if deficit <= 0:
            weights[0] = 1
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

    def dialog(show, title, text, **options):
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
                block = ccusage.get_active_block()
                poll["reset_at"] = block.reset_at if block else None
                poll["note"] = "" if block else "no active window yet"
            except Exception:  # noqa: BLE001
                poll["reset_at"] = None
                poll["note"] = "ccusage unavailable"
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
                    poll["sessions_note"] = "no live process view on this platform"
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

    def countdown_text():
        if not controller.is_watching():
            return "stopped"
        # The time the loop itself is armed for (see WatchController.next_fire), not
        # the estimate plus the offset: that missed the buffer, a retry at the
        # uncorrected reset, a re-arm on the sessions' own reset, and a fixed --at.
        corrected = controller.next_fire
        if corrected is None:
            return "watching · " + poll["note"] if poll["note"] else "watching…"
        secs = int((corrected - datetime.now(timezone.utc)).total_seconds())
        # Lead with the locked-in fire time — no "(corrected)" tag implying a hidden,
        # different (and likely wrong) estimate; this IS when it fires. The countdown
        # comes from the same helper as the "Fire at" hint, so the two lines can't
        # disagree about how long is left.
        return "fires %s · %s" % (corrected.astimezone().strftime("%H:%M"),
                                  format_countdown(secs))

    def set_buttons(active, stopping=False):
        # active: None (idle/error), "continue", or "quota". The active mode's
        # button becomes Stop; the other is disabled while a watch runs.
        if active is None:
            button.config(text="▶  Continue terminals", state="normal")
            quota_button.config(text="＋  Start quota", state="normal")
        elif active == "continue":
            button.config(text="Stopping…" if stopping else "⏹  Stop", state="disabled" if stopping else "normal")
            quota_button.config(text="＋  Start quota", state="disabled")
        else:  # quota
            quota_button.config(text="Stopping…" if stopping else "⏹  Stop", state="disabled" if stopping else "normal")
            button.config(text="▶  Continue terminals", state="disabled")

    def render_reset_field():
        # Repaint the "Fire at" entry/hint from the live estimate + current offset.
        # Skipped only while an invalid value is pending — the red hint stays up until
        # the user fixes or clears it.
        if override["bad"]:
            return
        # The toggle state drives both the hint wording (present tense only while it's
        # actually firing) and the field lock below.
        watching = controller.is_watching() or controller.is_stopping()
        entry_text, hint_text = format_reset_field(
            poll["reset_at"], override["offset"],
            watching=watching, quota=watch_mode["quota"])
        # The HINT is repainted whatever the cursor is doing. It carries a live
        # countdown now, so the old "skip the whole repaint while this field has
        # focus" guard froze it at whatever it said when the cursor landed — a cursor
        # merely LEFT in the field was enough to stop the clock.
        # Asked of Tcl, not root.focus_get(): that raises KeyError while one of Tk's own
        # dialogs (X11 draws them as Tcl widgets) has the focus, and an exception here
        # ends the refresh loop for good.
        focused = str(root.tk.call("focus")) == str(reset_entry)
        reset_hint.configure(text=hint_text, foreground=palette["faint"])
        # The entry TEXT is what must not move under the user: retyping it mid-edit
        # would stomp a half-typed time.
        if not focused and reset_entry.get() != entry_text:
            reset_entry.config(state="normal")  # an Entry must be enabled to edit it
            reset_entry.delete(0, "end")
            reset_entry.insert(0, entry_text)
        # Lock the field while a watch runs (settings apply at start) or before an
        # estimate exists (nothing to correct against yet) — pure decision in
        # reset_controls_state so it's unit-tested apart from this Tk glue. The lock
        # still applies with the cursor in the field once a watch is RUNNING, because
        # clicking a button doesn't reliably move focus off a ttk.Entry (see
        # start_watch) — skipping it there leaves an editable-looking field for the
        # whole watch, on a value that is already snapshotted and can't take effect.
        # An estimate going away mid-edit is the case that must NOT disable it: that
        # would strand a half-typed time behind a dead field.
        entry_enabled, btn_enabled = reset_controls_state(
            watching=watching, has_estimate=poll["reset_at"] is not None, offset=override["offset"])
        if watching or not focused:
            reset_entry.config(state="normal" if entry_enabled else "disabled")
        reset_estimate_btn.config(state="normal" if btn_enabled else "disabled")

    def commit_reset_time(*_):
        # Resolve the typed time into (offset, error) via the pure reset_commit_state.
        # Invalid input flags "bad" (the red hint survives the next refresh); a valid
        # value OR an emptied field clears it — so clearing after a typo un-blocks the
        # Start button, which refuses to run while "bad" is set.
        if controller.is_watching() or controller.is_stopping():
            return  # settings are locked while watching; ignore a stray late commit
        offset, error = reset_commit_state(poll["reset_at"], reset_entry.get(), override["offset"])
        override["offset"] = offset
        override["bad"] = error is not None
        if error is not None:
            reset_hint.configure(text=error, foreground=_NOTE_WARN)
            share_height()  # this hint just became the most important text
        else:
            render_reset_field()

    def use_estimate():
        override["offset"] = 0
        override["bad"] = False
        render_reset_field()

    def commit_on_return(_e):
        commit_reset_time()
        if not override["bad"]:
            root.focus_set()  # leave the field so render repaints the canonical hint
        return "break"        # don't ring the bell / insert a newline

    reset_entry.bind("<Return>", commit_on_return)
    reset_entry.bind("<FocusOut>", commit_reset_time)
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
        watching, stopping = controller.is_watching(), controller.is_stopping()
        mode = "quota" if watch_mode["quota"] else "continue"
        # the pre-watch explanation is only relevant before you start
        explain.config(text="" if watching or stopping else watch_explanation(app_cfg))
        if controller.error:
            set_dot(palette["error"])
            status.config(text="Stopped")
            detail.config(text="")
            note.configure(text=short_message(controller.error), foreground=_NOTE_WARN)
            set_buttons(None)
            if layout["told"] != controller.error:
                layout["told"] = controller.error  # once per failure, not every second
                # after(): a dialog opened right here would hold up this refresh loop
                root.after(0, tell_if_hidden, note, "Watch stopped", controller.error)
        elif stopping:
            set_dot(palette["stopping"])
            status.config(text="Stopping…")
            detail.config(text="finishing the current cycle")
            note.configure(text="", foreground=palette["muted"])
            set_buttons(mode, stopping=True)
        elif watching:
            set_dot(palette["watching"])
            status.config(text="WATCHING · quota" if watch_mode["quota"] else "WATCHING")
            detail.config(text=countdown_text())
            set_buttons(mode)
            text, color = watching_note(controller.last_warning, controller.last_fired, controller.fires)
            note.configure(text=short_message(text), foreground=color or palette["muted"])
        else:
            set_dot(palette["idle"])
            status.config(text="Idle")
            detail.config(text="resume terminals at each reset, or just keep a window open")
            note.configure(text="", foreground=palette["muted"])
            set_buttons(None)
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
        if controller.is_watching() or controller.is_stopping() or rem["phase"] != "idle":
            return  # (nor while Remove runs: it deletes what a watch would use)
        # Commit whatever is currently typed in the "Fire at" field FIRST. The offset
        # is otherwise only updated on the entry's <Return>/<FocusOut>, and clicking a
        # button doesn't reliably move focus off a ttk.Entry — so a user who edits the
        # time and clicks the button (without tabbing/Enter) would start on the OLD
        # value. Re-parsing here makes the latest typed time always take effect.
        commit_reset_time()
        if override["bad"]:
            # Invalid time typed: don't start on a stale value, and say why.
            tell_if_hidden(reset_hint, "Fire at", reset_hint.cget("text"))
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
        layout["told"], layout["warned"] = None, False  # the same failure twice is news
        controller.start(cfg)
        render_reset_field()  # lock the field NOW, not on the next refresh tick (~1s later)
        poll_ccusage()

    def toggle_continue():
        if controller.is_watching() or controller.is_stopping():
            if not watch_mode["quota"]:
                controller.request_stop()  # non-blocking
        else:
            start_watch(quota=False)

    def toggle_quota():
        if controller.is_watching() or controller.is_stopping():
            if watch_mode["quota"]:
                controller.request_stop()
        else:
            start_watch(quota=True)

    button.config(command=toggle_continue)
    quota_button.config(command=toggle_quota)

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
            if kind == "prompt" and not auto:
                upd["phase"] = "prompting"
                if dialog(
                    messagebox.askyesno,
                    "Update available",
                    "%s is available (you have v%s).\nDownload it and restart now?" % (info.latest, info.current),
                ):
                    _start_apply(info)
                else:
                    upd["msg"] = "update postponed"
                    upd["phase"] = "idle"
            else:
                # a startup auto-check (or any non-installable result) just reports
                # status + colours the button; it never pops a dialog.
                upd["msg"] = ("%s available — click ⟳ to update" % info.latest) if kind == "prompt" else msg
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
            update_status.configure(foreground=palette["faint"])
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

    def apply_opening_size(**measured):
        size, min_size = opening_size((root.winfo_reqwidth(), root.winfo_reqheight()),
                                      work_area((root.winfo_x(), root.winfo_y()), _BASE_SIZE[0]),
                                      **measured)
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
