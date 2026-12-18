"""Preflight checks: will claude-continue actually work on this machine?

Platform-aware (macOS / Windows / WSL): the terminal and agent checks adapt to
the detected OS. Each probe is injectable so the checks are unit-testable
without touching the real environment.
"""

from __future__ import annotations

import os
import platform as _platform
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone

from . import action as action_mod
from . import launchd as launchd_mod
from . import limits as limits_mod
from . import osenv, schedule
from . import scheduler as scheduler_mod
from . import winterm as winterm_mod
from .ccusage import CcusageUnavailable, get_active_block
from .config import MIN_TIMING_SECONDS, Config, timing_issues

OK = "ok"
WARN = "warn"
FAIL = "fail"

ITERM_APP = "/Applications/iTerm.app"


@dataclass
class Check:
    name: str
    status: str
    detail: str


def _fmt(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec="seconds")


def _check_python() -> Check:
    return Check("python", OK, "Python %s" % _platform.python_version())


def _check_platform() -> Check:
    return Check("platform", OK, osenv.detect())


def _check_ccusage(cfg: Config, probe, now) -> Check:
    if cfg.at or cfg.every_hours:
        return Check("ccusage", OK, "not needed (fixed schedule configured)")
    try:
        block = probe(cfg.timeout)
    except CcusageUnavailable as e:
        return Check("ccusage", FAIL, "%s — auto-detect won't work (use --at/--every, or install Node+ccusage)" % e)
    if block is None:
        return Check("ccusage", WARN, "reachable, but no active window right now (idle)")
    mins = max(0, int((block.reset_at - now()).total_seconds() // 60))
    return Check("ccusage", OK, "active window resets %s (in %dh %02dm)" % (_fmt(block.reset_at), mins // 60, mins % 60))


def _check_node(cfg: Config, which) -> Check:
    node = which("node") or which("npx")
    if not node:
        if cfg.at or cfg.every_hours:
            return Check("node", WARN, "node/npx not found — only needed for ccusage auto-detect")
        return Check("node", FAIL, "node/npx not found on PATH — ccusage auto-detect won't work")
    # The version-pinned-PATH concern is launchd-specific (the plist bakes a PATH).
    # Task Scheduler inherits the live user env, so on Windows just report presence.
    if osenv.uses_launchd():
        if launchd_mod.stable_node_dir():
            return Check("node", OK, "%s (a stable node dir will be on the launchd PATH)" % node)
        if launchd_mod.is_volatile_node_dir(node):
            return Check("node", WARN, "%s is version-pinned — re-run `claude-continue install` after upgrading node" % node)
    return Check("node", OK, node)


def _check_agent(describe) -> Check:
    word, detail = describe()
    return Check("agent", OK if word == "running" else WARN, detail)


def _check_config(cfg: Config) -> Check:
    for label, value in (("--at", cfg.at), ("--anchor", cfg.anchor)):
        if value:
            try:
                schedule.parse_hhmm(value)
            except ValueError as e:
                return Check("config", FAIL, "%s invalid: %s" % (label, e))
    # poll_interval / verify_delay only drive the ccusage auto-detect path, but
    # retry_interval also backs off after a failed fire (watch.py) and timeout
    # bounds the action subprocess (action.py) even under a fixed schedule.
    # clamp_timing() floors every interval at watch startup, so the live loop is
    # safe regardless; here we only surface the one a fixed-schedule run would
    # actually hit before that — retry_interval — to keep the preflight honest.
    issues = timing_issues(cfg)
    if cfg.at or cfg.every_hours:
        issues = [i for i in issues if i[0] == "retry_interval"]
    if issues:
        named = ", ".join("%s=%r" % (name, value) for name, value, _floor in issues)
        return Check("config", WARN, "non-positive timing value(s) %s — invalid; will be clamped to %ds" % (named, MIN_TIMING_SECONDS))
    if cfg.exec_cmd:
        action = "exec"
    elif cfg.start_window:
        action = "open window (quota)"
    elif cfg.tmux:
        action = "tmux" + (" -> %r" % cfg.session if cfg.session else "")
    elif cfg.keystroke_all and osenv.detect() == osenv.WINDOWS:
        action = "continue all Claude sessions (keystroke)"
    elif cfg.keystroke:
        action = "keystroke -> %r" % cfg.window_title
    elif cfg.session:
        action = "session %r" % cfg.session
    elif cfg.all_sessions:
        action = "all sessions"
    else:
        action = "filter %s" % cfg.filter
    if cfg.at:
        trigger = "fixed at %s" % cfg.at
    elif cfg.every_hours:
        trigger = "every %gh" % cfg.every_hours + (" from %s" % cfg.anchor if cfg.anchor else "")
    else:
        trigger = "ccusage auto"
    return Check("config", OK, "action=%s, trigger=%s, buffer=%ds" % (action, trigger, cfg.buffer))


def _check_action(cfg: Config, *, which, exists, preview, window_titles=None) -> Check:
    # Headless exec (explicit --exec, or quota mode's window-opener): must parse
    # and the binary must be resolvable.
    headless = cfg.exec_cmd or (cfg.window_cmd if cfg.start_window else None)
    if headless:
        kind = "exec" if cfg.exec_cmd else "window"
        try:
            argv = osenv.split_command(headless)
        except ValueError as e:
            return Check("action", FAIL, "%s command does not parse: %s" % (kind, e))
        if not argv:
            return Check("action", FAIL, "%s command is empty" % kind)
        if not which(argv[0]):
            return Check("action", WARN, "%s binary %r not found on PATH (must also be on the agent's PATH)" % (kind, argv[0]))
        return Check("action", OK, "headless %s: %s" % (kind, headless))

    # Compute plat ONCE here: it's used both in the resume-capability checks below and
    # in the "nothing to act on" branch (the keystroke_all case). Computing it inside
    # the `else` left it undefined on the tmux path -> NameError crashed doctor when a
    # `--tmux` config reached the empty-preview branch.
    plat = osenv.detect()
    # tmux is terminal-agnostic and checked before the platform paths (matches
    # action._resume), so a non-iTerm2 / Linux user can opt in anywhere.
    if cfg.tmux:
        if not which("tmux"):
            return Check("action", FAIL, "--tmux needs tmux, not found on PATH")
    else:
        # Capability check for the resume path.
        if plat == osenv.MACOS:
            if not exists(ITERM_APP):
                return Check("action", FAIL, "iTerm2 not found at %s — install it, or use --exec/--tmux/--keystroke" % ITERM_APP)
        elif cfg.keystroke_all and plat == osenv.WINDOWS:
            # "continue all": no single target window — the preview below lists the
            # actual running sessions (or warns if none are running right now).
            if not (which("powershell.exe") or which("powershell") or which("pwsh")):
                return Check("action", FAIL, "continue-all (keystroke) needs PowerShell, not found on PATH")
        elif cfg.keystroke:
            if not (which("powershell.exe") or which("powershell") or which("pwsh")):
                return Check("action", FAIL, "--keystroke needs PowerShell, not found on PATH")
            if not cfg.window_title:
                return Check("action", FAIL, "--window-title is empty, so SendKeys types "
                             "nowhere. Set it to the start or end of your terminal's title")
            # Honest probe: SendKeys types only when exactly one visible window's
            # title equals, starts with or ends with window_title, and the dry-run
            # preview below never looks — so without this the doctor green-lights a
            # target that matches no window, or several (Windows Terminal's title is
            # the active tab's name, not "Windows Terminal").
            titles = None
            if window_titles is not None:
                try:
                    titles = window_titles()
                except Exception:  # noqa: BLE001 - doctor must never raise
                    titles = None
            matching = (winterm_mod.count_matching_windows(cfg.window_title, titles)
                        if titles is not None else None)
            if matching is not None and matching > 1:
                # The SendKeys script refuses to guess between them, so every fire
                # would fail with "N windows match; typed nothing".
                return Check("action", FAIL,
                             "%d open windows have a title that starts or ends with "
                             "--window-title %r; SendKeys types only when exactly one does. "
                             "Make --window-title specific to one window"
                             % (matching, cfg.window_title))
            if matching == 0:
                unique = list(dict.fromkeys(titles or []))
                sample = ", ".join("%r" % t for t in unique[:6]) if unique else "(none open)"
                # The same visible top-level windows the SendKeys script searches.
                return Check("action", FAIL,
                             "couldn't find an open window whose title starts or ends with "
                             "--window-title %r, so SendKeys would have nothing to type into. "
                             "Set --window-title to text at the start or end of your "
                             "terminal's title. Open windows: %s" % (cfg.window_title, sample))
        else:
            return Check("action", WARN, "no resume action on %s — set --exec '<command>', --tmux or --keystroke" % plat)

    # Preview what would fire.
    try:
        out = preview()
    except action_mod.ActionError as e:
        return Check("action", WARN, str(e))
    except Exception as e:  # noqa: BLE001 - doctor must never raise
        return Check("action", WARN, "preview failed: %s — is the terminal running?" % e)
    if not out:
        # continue-all (Windows console injection) ignores filter/skip_busy, so
        # don't cite them there — they only govern the iTerm2/tmux broadcast.
        if cfg.keystroke_all and plat == osenv.WINDOWS:
            # An empty preview with the gate on usually means sessions ARE running
            # and simply aren't limited. Saying "no running Claude sessions" there
            # sends the user hunting for a process problem that doesn't exist; the
            # limits check below has the real story.
            if cfg.require_limit:
                return Check("action", WARN,
                             "nothing to resume right now — see the limits check for why")
            return Check("action", WARN, "no running Claude sessions to continue right now")
        return Check("action", WARN, "nothing to act on right now (filter %s, skip_busy=%s)" % (cfg.filter, cfg.skip_busy))
    return Check("action", OK, "%d target(s): %s" % (len(out), ", ".join(out)))


def run_checks(
    cfg: Config,
    *,
    which=shutil.which,
    iterm_exists=os.path.exists,
    ccusage_probe=get_active_block,
    scheduler_describe=None,
    action_preview=None,
    window_titles=None,
    now=None,
    session_states=None,
) -> list:
    """Run every preflight check and return the ordered list of results."""
    now = now or (lambda: datetime.now(timezone.utc))
    scheduler_describe = scheduler_describe or scheduler_mod.describe
    # Delegate the preview to the real action layer so it stays identical to what
    # would actually fire (dry-run never sends keystrokes).
    action_preview = action_preview or (lambda: action_mod.perform(cfg, dry_run=True))
    # Enumerate open window titles so the keystroke check can verify the target
    # window actually exists (only invoked on the Windows/WSL keystroke path).
    window_titles = window_titles or winterm_mod.list_window_titles

    return [
        _check_python(),
        _check_platform(),
        _check_ccusage(cfg, ccusage_probe, now),
        _check_node(cfg, which),
        _check_agent(scheduler_describe),
        _check_config(cfg),
        _check_action(cfg, which=which, exists=iterm_exists, preview=action_preview,
                      window_titles=window_titles),
        _check_limit_gate(cfg, now, states=session_states),
    ]


def _check_limit_gate(cfg: Config, now, states=None) -> Check:
    """Can we actually tell which sessions are waiting on a reset?

    With the gate on, an unreadable transcript means nothing is ever resumed. That
    failure is quiet by design (better silent than typing into working terminals),
    so the doctor is where it has to be loud.
    """
    if not cfg.require_limit:
        return Check("limits", WARN,
                     "gate OFF — every matching session gets the text, limited or not "
                     "(--require-limit turns it back on)")
    if cfg.exec_cmd or cfg.start_window:
        return Check("limits", OK, "not used by this action (no session is typed into)")
    states = states or action_mod.session_states
    # One clock read for the whole check: `now()` twice could classify the same
    # session either side of a staleness boundary and read as self-contradictory.
    at = now()
    try:
        found = states(cfg, at)
    except Exception as e:  # noqa: BLE001 - a probe must not fail the doctor
        return Check("limits", FAIL, "could not read session state: %s" % e)
    if not found:
        return Check("limits", WARN,
                     "no Claude sessions found — nothing would be resumed right now")
    unreadable = [label for label, state in found if not state.known]
    summary = "%d session(s): %s" % (len(found), limits_mod.summarise(found, at))
    if unreadable:
        return Check("limits", WARN,
                     "%s; no readable transcript for %s — those are held back, so a "
                     "reset would pass unnoticed" % (summary, ", ".join(unreadable)))
    capped = [label for label, state in found if state.capped and not state.stale(at)]
    if capped:
        # Not a failure of anything here — the gate is working exactly as designed —
        # but a capped session is stopped and no reset of ours frees it, so "all
        # checks passed" would send the user away from the one session that needs
        # them. It is the same reason the unreadable case is loud.
        return Check("limits", WARN,
                     "%s; %s on a model limit no `continue` clears — that one needs "
                     "you, not the watcher" % (summary, ", ".join(capped)))
    return Check("limits", OK, summary)


def worst_status(checks) -> str:
    statuses = {c.status for c in checks}
    if FAIL in statuses:
        return FAIL
    if WARN in statuses:
        return WARN
    return OK
