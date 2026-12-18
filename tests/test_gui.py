import logging
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

import _support  # noqa: F401
from _support import utc

from claude_continue import gui, limits, osenv, schedule
from claude_continue.action import ActionError
from claude_continue.config import Config
from claude_continue.gui import (
    WatchController,
    remove_outcome,
    stop_before_remove,
    begin_apply,
    capped_in,
    dialog_text,
    effective_cfg,
    fallback_area,
    fitted_geometry,
    ROW_COVERED,
    ROW_LIMITED,
    format_countdown,
    format_instances,
    HELPER_LINES,
    LIMIT_NOT_SAVED,
    HINT_CHECKING,
    HINT_ESTIMATE,
    HINT_FAR_TIME,
    HINT_NEXT_WINDOW,
    HINT_NO_WINDOW,
    HINT_OPENING,
    HINT_SET,
    HINT_UNKNOWN,
    NOTE_IDLE,
    fire_view,
    how_it_works,
    primary_label,
    typed_instant,
    typed_time_fate,
    commit_typed,
    typed_time_expired,
    settled_field_text,
    dropped_field_text,
    help_text_height,
    help_window_x,
    wrapped_lines,
    timing_explanation,
    recheck_field,
    settle_field,
    can_start_watch,
    NOTE_UPDATING,
    field_anchor,
    UPDATE_RESTARTING,
    UPDATE_LINE_READY,
    UPDATE_LINE_WAITS,
    SESSIONS_NOT_LISTED,
    update_action,
    UPDATE_WAITS_FOR_WATCH,
    HINT_PAST_TIME,
    watch_commands,
    swap_settled,
    focus_after_swap,
    estimate_moved_under,
    field_follows,
    apply_poll,
    recommit_on_estimate,
    start_blocked_by,
    hand_over,
    field_edited,
    due_in_force,
    refusal_on_tick,
    settle_clock as _settle_clock,
    NOTE_NOW,
    DUE_NOW,
    update_prompt_text,
    status_text,
    watch_panel_text,
    height_to_give,
    instance_mark,
    instance_rows,
    instance_tone,
    is_shortened,
    limit_mode_enabled,
    limit_mode_hint,
    format_sessions,
    offset_from_clock,
    opening_size,
    parse_reset_input,
    reset_commit_state,
    reset_controls_state,
    settle_clock,
    should_annotate_continue,
    should_auto_recheck,
    short_message,
    shrink_gaps,
    update_button_color,
    update_button_label,
    update_decision,
    watch_explanation,
    watching_note,
    win_instances_mode,
)
from claude_continue.gui import (_BTN_UPDATE_AVAILABLE, _BTN_UP_TO_DATE, _HIDDEN_CHROME, _MAX_DIALOG_CHARS,
                                 _MAX_MESSAGE_CHARS, _MAX_SESSIONS_SHOWN, _NOTE_OK, _NOTE_WARN, _PALETTE,
                                 _pick_family)
from claude_continue.lock import AlreadyRunning
from claude_continue.update import UpdateInfo


def _blocking_runner(cfg, *, logger, stop, sleep, use_lock, **kw):
    while not stop():
        sleep(0.05)


def _wait(pred, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


class _ForcePlatform:
    """Force osenv.detect() via the platform env var, restoring it on exit."""

    def __init__(self, plat):
        self.plat = plat

    def __enter__(self):
        self._old = os.environ.get(osenv.PLATFORM_ENV)
        os.environ[osenv.PLATFORM_ENV] = self.plat
        return self

    def __exit__(self, *exc):
        if self._old is None:
            os.environ.pop(osenv.PLATFORM_ENV, None)
        else:
            os.environ[osenv.PLATFORM_ENV] = self._old


class TestCloseLog(unittest.TestCase):
    def test_the_log_file_can_be_deleted_after(self):
        # The window held gui.log open in the settings folder: on Windows Remove
        # could never delete the folder.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "gui.log")
        c = WatchController(runner=lambda *a, **k: None, log_path=path)
        c.record("hello")
        c.close_log()
        os.remove(path)  # raises on Windows while the file is open
        self.assertFalse(os.path.exists(path))
        c.record("after")  # nothing reopens it
        self.assertFalse(os.path.exists(path))
        c.reopen_log()  # Remove failed, the window stays: the trail goes on
        c.record("again")
        self.assertTrue(os.path.exists(path))
        c.close_log()
        # a folder Remove did delete is not made again
        sub = os.path.join(d, "gone")
        c2 = WatchController(runner=lambda *a, **k: None, log_path=os.path.join(sub, "gui.log"))
        c2.close_log()
        shutil.rmtree(sub)
        c2.reopen_log()
        self.assertFalse(os.path.exists(sub))

    def test_remove_does_not_go_on_while_the_watch_runs(self):
        # stop() returns after its timeout with the watch alive: it could still
        # fire, and holds what Remove deletes.
        class Stuck:
            closed = False

            def stop(self, timeout):
                pass

            def is_watching(self):
                return True

            def close_log(self):
                self.closed = True

        c = Stuck()
        self.assertIn("didn't stop in time", stop_before_remove(c, timeout=0))
        self.assertFalse(c.closed)

        class Stopped(Stuck):
            def is_watching(self):
                return False

        c = Stopped()
        self.assertIsNone(stop_before_remove(c, timeout=0))
        self.assertTrue(c.closed)


class TestRemoveOutcome(unittest.TestCase):
    def test_it_says_why_the_app_stayed(self):
        # The reasons Remove logged were collected and never shown.
        summary = {"frozen": True, "bundle_scheduled": False, "bundle": r"C:\app"}
        phase, text = remove_outcome(summary, ["agent removal failed: denied"])
        self.assertEqual(phase, "error")
        self.assertIn(r"C:\app", text)
        self.assertIn("agent removal failed: denied", text)
        # with errors it doesn't claim the agent and the settings went
        self.assertTrue(text.startswith("Removed what it could"))
        phase, text = remove_outcome(summary, [])
        self.assertTrue(text.startswith("Removed your settings and the background agent"))
        # the app's own deletion failing is not a step before it: those went
        phase, text = remove_outcome(summary, ["couldn't schedule bundle deletion: x"])
        self.assertTrue(text.startswith("Removed your settings and the background agent"))
        self.assertIn("couldn't schedule bundle deletion: x", text)

    def test_a_kept_app_is_said_to_be_kept(self):
        # DECISION U28: not "delete it manually", but run Remove again
        phase, text = remove_outcome({"frozen": True, "bundle_scheduled": False,
                                      "bundle": r"C:\app", "kept": True},
                                     ["agent removal failed: denied"])
        self.assertEqual(phase, "error")
        self.assertIn("kept the app", text)
        self.assertNotIn("manually", text)
        phase, text = remove_outcome({"frozen": False, "bundle_scheduled": False,
                                      "kept_settings": True}, ["agent removal failed: x"])
        self.assertTrue(text.startswith("Removed what it could. Your settings are kept: "))
        self.assertIn("runs with them. These steps failed:", text)
        # frozen with no app to schedule: the settings are said, and no "manually"
        phase, text = remove_outcome({"frozen": True, "bundle_scheduled": False,
                                      "bundle": None, "agent_failed": True,
                                      "kept_settings": True}, ["agent removal failed: x"])
        self.assertIn("settings are kept", text)
        self.assertNotIn("manually", text)

    def test_done_when_the_app_goes_or_isnt_frozen(self):
        # the delete helper waits for the window: it closes at once
        self.assertEqual(remove_outcome({"frozen": True, "bundle_scheduled": True}, ["x"]),
                         ("done", None))
        self.assertEqual(remove_outcome({"frozen": False, "bundle_scheduled": False}, []),
                         ("done", None))

    def test_steps_that_failed_are_shown_when_nothing_waits(self):
        # from source no helper waits: the failures are said before the window goes
        phase, text = remove_outcome({"frozen": False, "bundle_scheduled": False},
                                     ["agent removal failed: denied"])
        self.assertEqual(phase, "done_warn")
        self.assertIn("agent removal failed: denied", text)


class TestBeginApply(unittest.TestCase):
    def test_a_refusal_is_said_before_downloading(self):
        info = type("Info", (), {"latest": "v0.16.0"})()
        upd = {"phase": "prompting", "msg": ""}

        def refuse():
            raise RuntimeError("the temp folder contains characters")

        # any exception, not only UpdateError: on the UI thread it ended the poll
        self.assertFalse(begin_apply(upd, info, refuse))
        self.assertEqual(upd["phase"], "error")
        self.assertIn("temp folder", upd["error"])
        self.assertNotIn("downloading", upd["msg"])
        upd = {"phase": "prompting", "msg": ""}
        self.assertTrue(begin_apply(upd, info, lambda: None))
        self.assertEqual((upd["phase"], upd["msg"]), ("applying", "downloading v0.16.0…"))


class TestWatchController(unittest.TestCase):
    def test_start_then_stop(self):
        c = WatchController(runner=_blocking_runner)
        c.start(cfg=object())
        self.assertTrue(_wait(c.is_watching))
        c.stop(timeout=2)
        self.assertFalse(c.is_watching())

    def test_request_stop_is_nonblocking_and_reports_stopping(self):
        # a runner that ignores the stop Event (simulates an in-flight, uninterruptible
        # osascript fire) until released — request_stop must NOT block on it
        release = threading.Event()

        def runner(cfg, *, logger, stop, sleep, use_lock, **kw):
            release.wait(3)  # blocks regardless of the stop Event

        c = WatchController(runner=runner)
        c.start(object())
        self.assertTrue(_wait(c.is_watching))

        t0 = time.time()
        c.request_stop()
        self.assertLess(time.time() - t0, 0.5, "request_stop must return immediately")
        self.assertTrue(c.is_stopping())   # requested, but worker still alive
        self.assertTrue(c.is_watching())

        release.set()  # let the "fire" finish
        self.assertTrue(_wait(lambda: not c.is_watching()))
        self.assertFalse(c.is_stopping())

    def test_a_typed_time_and_its_instant_reach_the_loop_together(self):
        # Without the instant, the loop took the next HH:MM after Start: a Start a
        # moment after it made parked sessions wait a day.
        seen = []

        def runner(cfg, *, logger, stop, sleep, use_lock, **kw):
            seen.append(kw)

        at = datetime(2026, 6, 14, 8, tzinfo=timezone.utc)
        c = WatchController(runner=runner)
        c.start(object(), fire_clock=(8, 0), fire_at=at)
        self.assertTrue(_wait(lambda: seen and not c.is_watching()))
        c.start(object())
        self.assertTrue(_wait(lambda: len(seen) == 2 and not c.is_watching()))
        self.assertEqual(seen, [{"fire_clock": (8, 0), "fire_at": at}, {}])

    def test_double_start_is_noop(self):
        calls = []

        def runner(cfg, *, logger, stop, sleep, use_lock, **kw):
            calls.append(1)
            while not stop():
                sleep(0.05)

        c = WatchController(runner=runner)
        c.start(object())
        self.assertTrue(_wait(c.is_watching))
        c.start(object())  # already running -> no-op
        time.sleep(0.15)
        c.stop(timeout=2)
        self.assertEqual(len(calls), 1)

    def test_already_running_surfaces_error(self):
        def runner(cfg, *, logger, stop, sleep, use_lock, **kw):
            raise AlreadyRunning(4321)

        c = WatchController(runner=runner)
        c.start(object())
        self.assertTrue(_wait(lambda: not c.is_watching() and c.error))
        self.assertIn("4321", c.error)

    def test_action_error_surfaces(self):
        def runner(cfg, *, logger, stop, sleep, use_lock, **kw):
            raise ActionError("no resume action")

        c = WatchController(runner=runner)
        c.start(object())
        self.assertTrue(_wait(lambda: c.error is not None))
        self.assertIn("no resume action", c.error)

    def test_fire_tap_counts_only_real_fires(self):
        # the tap runs synchronously inside logger.info, so once `logged` is set
        # all three records have been processed — deterministic, not timing-based
        logged = threading.Event()

        def runner(cfg, *, logger, stop, sleep, use_lock, **kw):
            logger.info("armed: fire at 19:00")     # not a fire
            logger.info("fired -> %s", ["sessA"])    # counts
            logger.info("fire failed: iTerm down")   # must NOT count
            logged.set()
            while not stop():
                sleep(0.05)

        c = WatchController(runner=runner)
        c.start(object())
        self.assertTrue(logged.wait(3))
        self.assertEqual(c.fires, 1)
        self.assertIsNotNone(c.last_fired)
        c.stop(timeout=2)

    def test_next_fire_is_the_time_the_loop_armed_not_the_estimate(self):
        # The window's countdown used to add the GUI offset to the ccusage estimate,
        # missing the buffer (and every retry/re-arm). It now reads the loop's own
        # "armed" record. Real watch.run, fake world.
        from claude_continue import watch as watch_mod
        from claude_continue.config import Config
        from claude_continue.model import Block
        reset = utc(2026, 1, 2, 15)
        block = Block(id="b", start=reset - timedelta(hours=5), end=reset,
                      actual_end=None, is_active=True, is_gap=False)
        cfg = Config(buffer=90, reset_offset=600)

        def runner(cfg, *, logger, stop, sleep, use_lock, **kw):
            watch_mod.run(cfg, logger=logger, stop=stop, sleep=sleep, use_lock=False,
                          clock=lambda: utc(2026, 1, 2, 12), get_block=lambda t: block,
                          perform=lambda c, dry_run=False: [], snapshot=lambda: None)

        c = WatchController(runner=runner)
        c.start(cfg)
        self.assertTrue(_wait(lambda: c.next_fire is not None))
        self.assertEqual(c.next_fire, reset + timedelta(seconds=600 + 90))
        c.stop(timeout=2)
        self.assertIsNone(c.next_fire)  # nothing is armed once it has stopped

    def test_a_poll_clears_the_armed_time(self):
        logged = threading.Event()

        def runner(cfg, *, logger, stop, sleep, use_lock, **kw):
            logger.info("armed: fire at x", extra={"cc_fire_at": utc(2026, 1, 2, 15)})
            logger.info("idle (no active window); polling in 60s")
            logged.set()
            while not stop():
                sleep(0.05)

        c = WatchController(runner=runner)
        c.start(object())
        self.assertTrue(logged.wait(3))
        self.assertIsNone(c.next_fire)
        c.stop(timeout=2)

    def test_warning_is_surfaced(self):
        # a failed fire logs at WARNING; the controller must capture it so the UI
        # can show it (previously these went nowhere and the failure was silent).
        logged = threading.Event()

        def runner(cfg, *, logger, stop, sleep, use_lock, **kw):
            logger.warning("fire failed: window not found: Windows Terminal")
            logged.set()
            while not stop():
                sleep(0.05)

        c = WatchController(runner=runner)
        c.start(object())
        self.assertTrue(logged.wait(3))
        self.assertTrue(_wait(lambda: c.last_warning is not None))
        self.assertIn("window not found", c.last_warning[1])
        c.stop(timeout=2)

    def test_real_fire_clears_a_prior_warning(self):
        done = threading.Event()

        def runner(cfg, *, logger, stop, sleep, use_lock, **kw):
            logger.warning("fire failed: boom")     # sets last_warning
            logger.info("fired -> %s", ["sessA"])    # a real fire clears it
            done.set()
            while not stop():
                sleep(0.05)

        c = WatchController(runner=runner)
        c.start(object())
        self.assertTrue(done.wait(3))
        self.assertIsNone(c.last_warning)
        self.assertEqual(c.fires, 1)
        c.stop(timeout=2)

    def test_info_records_do_not_set_warning(self):
        logged = threading.Event()

        def runner(cfg, *, logger, stop, sleep, use_lock, **kw):
            logger.info("armed: fire at 19:00")  # INFO must not register as a warning
            logged.set()
            while not stop():
                sleep(0.05)

        c = WatchController(runner=runner)
        c.start(object())
        self.assertTrue(logged.wait(3))
        self.assertIsNone(c.last_warning)
        c.stop(timeout=2)

    def test_log_path_persists_watch_output(self):
        import os as _os
        import shutil
        import tempfile

        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        # a non-existent parent dir must be created (best-effort)
        path = _os.path.join(d, "sub", "gui.log")
        done = threading.Event()

        def runner(cfg, *, logger, stop, sleep, use_lock, **kw):
            logger.info("watch started")
            logger.warning("fire failed: boom")
            done.set()
            while not stop():
                sleep(0.05)

        c = WatchController(runner=runner, log_path=path)
        # close the file handler on teardown so the rotating log isn't left open
        self.addCleanup(lambda: [h.close() for h in list(c._logger.handlers)])
        c.start(object())
        self.assertTrue(done.wait(3))
        c.stop(timeout=2)
        with open(path, encoding="utf-8") as f:
            contents = f.read()
        self.assertIn("watch started", contents)
        self.assertIn("fire failed: boom", contents)

    def test_default_gui_log_path_lives_beside_the_config(self):
        from claude_continue.config import CONFIG_PATH
        from claude_continue.gui import _default_gui_log_path
        self.assertEqual(_default_gui_log_path().parent, CONFIG_PATH.parent)
        self.assertEqual(_default_gui_log_path().name, "gui.log")


class TestUnexpectedWatchError(unittest.TestCase):
    def test_full_error_is_logged_and_does_not_linger_into_the_next_watch(self):
        detail = "boom " * 200 + "the useful end"

        def failing(cfg, **kw):
            raise RuntimeError(detail)

        c = WatchController(runner=failing)
        c.start(Config())
        self.assertTrue(_wait(lambda: c.last_warning is not None))
        self.assertIn("the useful end", c.last_warning[1])
        self.assertIn("the useful end", c.error)
        self.assertTrue(_wait(lambda: not c.is_watching()))
        c._runner = _blocking_runner
        c.start(Config())
        self.assertIsNone(c.last_warning)
        self.assertIsNone(c.error)
        c.stop()


class TestFormatSessions(unittest.TestCase):
    def test_none_shows_checking(self):
        self.assertIn("checking", format_sessions(None, "", watching=False, cfg=Config()))

    def test_none_shows_note(self):
        self.assertIn("not running", format_sessions(None, "iTerm2 not running?", watching=False, cfg=Config()))

    def test_empty(self):
        self.assertIn("none found", format_sessions([], "", watching=False, cfg=Config()))

    def test_not_watching_lists_status_without_affect(self):
        out = format_sessions([("A", "working"), ("B", "idle")], "", watching=False, cfg=Config())
        self.assertIn("working", out)
        self.assertIn("idle", out)
        self.assertIn("A", out)
        self.assertNotIn("will resume", out)
        self.assertNotIn("skipped", out)

    def test_watching_marks_idle_resume_and_busy_skipped(self):
        out = format_sessions([("A", "working"), ("B", "idle")], "", watching=True, cfg=Config())
        self.assertIn("will resume", out)       # idle session
        self.assertIn("skipped (busy)", out)    # working session, skip_busy default

    def test_watching_force_resumes_busy(self):
        out = format_sessions([("A", "working")], "", watching=True, cfg=Config(force=True))
        self.assertIn("will resume", out)
        self.assertNotIn("skipped", out)

    def test_watching_no_skip_busy_resumes_busy(self):
        out = format_sessions([("A", "working")], "", watching=True, cfg=Config(skip_busy=False))
        self.assertIn("will resume", out)

    def test_watching_exec_mode_is_headless(self):
        out = format_sessions([("A", "idle")], "", watching=True, cfg=Config(exec_cmd="claude -p go"))
        self.assertIn("headless", out)
        self.assertNotIn("will resume", out)

    def test_long_list_truncated(self):
        many = [("S%d" % i, "idle") for i in range(12)]
        out = format_sessions(many, "", watching=False, cfg=Config())
        self.assertIn("...and 4 more", out)  # 12 - 8


class TestWatchExplanation(unittest.TestCase):
    def test_default_explains_continue_to_idle_and_skip_busy(self):
        out = watch_explanation(Config())
        self.assertIn("window to reset", out)
        self.assertIn("continue", out)            # the default text it sends
        self.assertIn("idle Claude sessions", out)
        self.assertIn("Busy sessions are skipped", out)

    def test_quota_mode_describes_opening_a_window(self):
        out = watch_explanation(Config(start_window=True))
        self.assertIn("window", out)
        self.assertIn("headlessly", out)
        self.assertNotIn("sends", out)  # not the resume/broadcast wording

    def test_exec_mode_describes_headless_command(self):
        out = watch_explanation(Config(exec_cmd="claude -p go"))
        self.assertIn("claude -p go", out)
        self.assertIn("headlessly", out)
        self.assertNotIn("Busy sessions", out)    # no iTerm broadcast in exec mode

    def test_session_targeted(self):
        out = watch_explanation(Config(session="work"))
        self.assertIn("work", out)
        self.assertIn("session", out)

    def test_force_includes_busy(self):
        out = watch_explanation(Config(force=True))
        self.assertIn("force is on", out)

    def test_skip_busy_off(self):
        out = watch_explanation(Config(skip_busy=False))
        self.assertIn("skip-busy is off", out)

    def test_keystroke_on_windows_describes_window_not_iterm(self):
        with _ForcePlatform("windows"):
            out = watch_explanation(Config(keystroke=True, window_title="My Term"))
        self.assertIn("My Term", out)
        self.assertNotIn("iTerm2", out)
        self.assertNotIn("Busy sessions", out)   # keystroke has no skip-busy concept

    def test_keystroke_all_on_windows_describes_every_session(self):
        # require_limit=False is the mode this sentence describes; with the gate on
        # the wording tracks the switch instead (see TestLimitModeSwitch).
        with _ForcePlatform("windows"):
            out = watch_explanation(Config(keystroke_all=True, require_limit=False))
        self.assertIn("every running Claude session", out)
        self.assertNotIn("iTerm2", out)

    def test_keystroke_on_macos_falls_through_to_iterm(self):
        # keystroke is a no-op on macOS (action routes to the iTerm broadcast)
        with _ForcePlatform("macos"):
            out = watch_explanation(Config(keystroke=True))
        self.assertIn("iTerm2", out)

    def test_tmux_wins_over_keystroke_on_windows(self):
        with _ForcePlatform("windows"):
            out = watch_explanation(Config(keystroke=True, tmux=True))
        self.assertIn("tmux", out)


class TestEffectiveCfg(unittest.TestCase):
    def test_windows_defaults_to_keystroke(self):
        with _ForcePlatform("windows"):
            self.assertTrue(effective_cfg(Config()).keystroke)

    def test_windows_defaults_to_continue_all(self):
        # native Windows continues EVERY running Claude session (the panel lists
        # them), not just one window
        with _ForcePlatform("windows"):
            self.assertTrue(effective_cfg(Config()).keystroke_all)

    def test_wsl_defaults_to_single_keystroke_not_all(self):
        # WSL can't enumerate the Linux Claude proc, so it stays single-window
        with _ForcePlatform("wsl"):
            cfg = effective_cfg(Config())
            self.assertTrue(cfg.keystroke)
            self.assertFalse(cfg.keystroke_all)

    def test_wsl_defaults_to_keystroke(self):
        with _ForcePlatform("wsl"):
            self.assertTrue(effective_cfg(Config()).keystroke)

    def test_macos_unchanged(self):
        with _ForcePlatform("macos"):
            self.assertFalse(effective_cfg(Config()).keystroke)

    def test_configured_exec_not_overridden(self):
        with _ForcePlatform("windows"):
            cfg = effective_cfg(Config(exec_cmd="claude -p go"))
        self.assertFalse(cfg.keystroke)  # exec is the action; don't force keystroke

    def test_configured_tmux_not_overridden(self):
        with _ForcePlatform("windows"):
            self.assertFalse(effective_cfg(Config(tmux=True)).keystroke)

    def test_does_not_mutate_input(self):
        with _ForcePlatform("windows"):
            original = Config()
            effective_cfg(original)
        self.assertFalse(original.keystroke)  # replace() returns a copy

    def test_explanation_on_windows_default_is_not_iterm(self):
        # The GUI applies effective_cfg before explaining, so a zero-config Windows
        # user sees the continue-all wording, never "iTerm2".
        with _ForcePlatform("windows"):
            out = watch_explanation(effective_cfg(Config(require_limit=False)))
        self.assertNotIn("iTerm2", out)
        self.assertIn("every running Claude session", out)  # continues all, not one window


class TestWinInstancesMode(unittest.TestCase):
    def test_true_on_native_windows(self):
        with _ForcePlatform("windows"):
            self.assertTrue(win_instances_mode(Config()))

    def test_false_when_tmux(self):
        with _ForcePlatform("windows"):
            self.assertFalse(win_instances_mode(Config(tmux=True)))

    def test_false_on_macos(self):
        with _ForcePlatform("macos"):
            self.assertFalse(win_instances_mode(Config()))

    def test_false_on_wsl(self):
        # WSL's Claude is a Linux process Win32_Process can't see.
        with _ForcePlatform("wsl"):
            self.assertFalse(win_instances_mode(Config()))


class TestFormatInstances(unittest.TestCase):
    def test_none_shows_checking(self):
        self.assertIn("checking", format_instances(None, ""))

    def test_none_shows_note(self):
        self.assertIn("failed", format_instances(None, "instance list query failed: x"))

    def test_empty_says_none_running(self):
        self.assertIn("none running", format_instances([], ""))

    def test_lists_instances_with_count_and_pid(self):
        out = format_instances([("claude", "22108"), ("claude", "35552")], "")
        self.assertIn("Claude instances (2):", out)
        self.assertIn("22108", out)
        self.assertIn("35552", out)
        self.assertIn("claude", out)

    def test_node_instance_reads_as_claude(self):
        # an npm node-based instance is still a Claude instance — label it so.
        out = format_instances([("node", "900")], "")
        self.assertIn("claude (node)", out)

    def test_long_list_truncated(self):
        many = [("claude", str(i)) for i in range(12)]
        out = format_instances(many, "")
        self.assertIn("...and 4 more", out)

    def test_not_watching_has_no_affect_annotation(self):
        out = format_instances([("claude", "22108")], "", watching=False)
        self.assertNotIn("will continue", out)

    def test_watching_marks_each_instance_will_continue(self):
        out = format_instances([("claude", "22108"), ("claude", "35552")], "", watching=True)
        self.assertEqual(out.count("-> will continue"), 2)  # both get a continue

    def test_row_names_the_working_folder(self):
        # each row says WHICH terminal it is, so rows can't be mis-attributed
        # to the wrong terminal ("claude · HRManager", not four identical rows).
        out = format_instances([("claude", "11672", "D:\\koodaamista\\HRManager\\")], "")
        self.assertIn("claude · HRManager", out)

    def test_row_without_cwd_stays_anonymous(self):
        out = format_instances([("claude", "22108", "")], "")
        self.assertIn("claude", out)
        self.assertNotIn("·", out)

    def test_long_label_truncated_to_fit_card(self):
        # the WHOLE label is capped (not just the folder), so the node-CLI shape
        # "claude (node) · <folder>" can't outgrow the card either.
        out = format_instances(
            [("claude", "1", "D:\\koodaamista\\mikkonumminen.dev-and-then-some"),
             ("node", "2", "D:\\koodaamista\\another-very-long-folder-name")], "")
        self.assertNotIn("and-then-some", out)
        self.assertNotIn("very-long-folder-name", out)
        for line in out.splitlines()[1:]:
            self.assertLessEqual(len(line), 60)  # bullet+label+annotation+pid budget
        self.assertEqual(out.count("…"), 2)

    def test_skip_dir_row_marked_skipped_not_continued(self):
        # panel/action agreement: the row skip_dirs excludes must SAY so — and must
        # never claim "-> will continue" — even mid-watch. Same matcher as the action.
        out = format_instances(
            [("claude", "1", "D:\\koodaamista\\HRManager\\"),
             ("claude", "2", "D:\\koodaamista\\web\\")],
            "", watching=True, skip_dirs=["HRManager"])
        self.assertEqual(out.count("-> will continue"), 1)
        self.assertEqual(out.count("skipped"), 1)

    def test_skip_annotation_shown_even_while_idle(self):
        # skip_dirs is standing config, not a watch-time effect
        out = format_instances([("claude", "1", "D:\\x\\HRManager")], "",
                               watching=False, skip_dirs=["HRManager"])
        self.assertIn("skipped", out)


class TestInstancePanelWithLimitGate(unittest.TestCase):
    """The panel must promise only what the limit gate will actually do.

    "-> will continue" on every row was true before the gate existed and became a
    lie the moment it did: the gate resumes only sessions parked on a spent limit,
    so a panel claiming five resumes while none happen is the same panel-vs-action
    gap that made a silent watcher impossible to debug.
    """

    NOW = utc(2026, 8, 5, 6)

    def _state(self, **kw):
        return limits.LimitState(**kw)

    def test_only_the_spent_limit_row_promises_a_continue(self):
        states = {
            "D:\\a": self._state(known=True, limited=True, kind="session",
                                 reset_at=self.NOW - timedelta(minutes=1)),
            "D:\\b": self._state(known=True, limited=True, kind="session",
                                 reset_at=self.NOW + timedelta(hours=1)),
            "D:\\c": limits.NOT_LIMITED,
        }
        out = format_instances(
            [("claude", "1", "D:\\a"), ("claude", "2", "D:\\b"), ("claude", "3", "D:\\c")],
            "", watching=True, states=states, now=self.NOW)
        self.assertEqual(out.count("-> will continue"), 1)
        self.assertIn("waits for", out)
        self.assertIn("not limited", out)

    def test_idle_panel_reports_state_without_promising_action(self):
        states = {"D:\\a": self._state(known=True, limited=True, kind="session",
                                       reset_at=self.NOW - timedelta(minutes=1))}
        out = format_instances([("claude", "1", "D:\\a")], "", watching=False,
                               states=states, now=self.NOW)
        self.assertIn("limit spent", out)
        self.assertNotIn("will continue", out)

    def test_unreadable_state_says_so_rather_than_going_blank(self):
        out = format_instances([("claude", "1", "D:\\a")], "", watching=True,
                               states={}, now=self.NOW)
        self.assertIn("state unknown", out)

    def test_model_cap_row_is_not_promised_a_continue(self):
        states = {"D:\\a": self._state(known=True, limited=True, kind="model")}
        out = format_instances([("claude", "1", "D:\\a")], "", watching=True,
                               states=states, now=self.NOW)
        self.assertIn("model limit", out)
        self.assertNotIn("will continue", out)

    def test_model_cap_waiting_on_a_reset_does_not_read_as_a_queue_position(self):
        # The reset is real and worth showing — it says when the model comes back —
        # but it is not a place in a queue: `continue` cannot clear a model cap.
        # Through the kind-blind "waits for HH:MM" branch this row read word for word
        # like the session row beside it, which the watch really does resume, leaving
        # only the colour to tell them apart.
        reset = self.NOW + timedelta(hours=2)
        states = {"D:\\a": self._state(known=True, limited=True, kind="model",
                                       reset_at=reset),
                  "D:\\b": self._state(known=True, limited=True, kind="session",
                                       reset_at=reset)}
        out = format_instances([("claude", "1", "D:\\a"), ("claude", "2", "D:\\b")],
                               "", watching=True, states=states, now=self.NOW)
        local = reset.astimezone().strftime("%H:%M")
        self.assertIn("model cap %s" % local, out)   # the fact, without the promise
        self.assertEqual(out.count("waits for"), 1)  # the session row, and only it

    def test_an_abandoned_model_cap_still_ages_out(self):
        # past the resume window it is an abandoned session like any other, and the
        # kind stops being the interesting part of the row.
        states = {"D:\\a": self._state(
            known=True, limited=True, kind="model",
            reset_at=self.NOW - limits.RESUME_WINDOW - timedelta(hours=1))}
        out = format_instances([("claude", "1", "D:\\a")], "", watching=True,
                               states=states, now=self.NOW)
        self.assertIn("old limit", out)
        self.assertNotIn("model limit", out)

    def test_gate_off_keeps_the_old_annotation(self):
        out = format_instances([("claude", "1", "D:\\a")], "", watching=True,
                               states=None, now=self.NOW)
        self.assertIn("-> will continue", out)

    def test_skip_dirs_still_wins_over_limit_state(self):
        states = {"D:\\x\\HRManager": self._state(known=True, limited=True, kind="session")}
        out = format_instances([("claude", "1", "D:\\x\\HRManager")], "", watching=True,
                               skip_dirs=["HRManager"], states=states, now=self.NOW)
        self.assertIn("skipped", out)
        self.assertNotIn("will continue", out)


def _relative_luminance(colour):
    """WCAG 2.x relative luminance of a "#rrggbb" string."""
    channels = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(fg, bg):
    lighter, darker = sorted((_relative_luminance(fg), _relative_luminance(bg)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


class TestRowTintContrast(unittest.TestCase):
    """The row tints carry meaning, so they have to be readable, not just visible.

    They are small monospace text on the white card — the size class WCAG holds to
    4.5:1 — and the obvious shades (the watching dot's green, a friendly amber) both
    land just under it. Pinning the ratio keeps the next round of colour tuning from
    walking back over that line, which is the kind of regression nobody sees in a
    screenshot.
    """

    def test_both_tints_clear_wcag_aa_on_the_card(self):
        for key in ("row_limited", "row_covered"):
            ratio = _contrast(_PALETTE[key], _PALETTE["surface"])
            # the RAW ratio: rounding to 2 places first pulls 4.4952 (a fail) up to
            # 4.5 (a pass), which is exactly the walk-back over the line this pins.
            self.assertGreaterEqual(ratio, 4.5,
                                    "%s is %.4f:1 on the card" % (key, ratio))

    def test_every_text_colour_clears_aa_where_it_is_drawn(self):
        # Every colour the window paints text in, on what it is painted on. The
        # disabled grey is left out: WCAG exempts inactive controls.
        P = _PALETTE
        pairs = [("text", P["text"], P["bg"]), ("muted", P["muted"], P["bg"]),
                 ("muted on card", P["muted"], P["surface"]),
                 ("button text", P["accent_fg"], P["accent"]),
                 ("pressed button", P["accent_fg"], P["accent_hi"]),
                 ("secondary", P["sec_text"], P["bg"]), ("warning", _NOTE_WARN, P["bg"]),
                 ("fired", _NOTE_OK, P["bg"]), ("up to date", _BTN_UP_TO_DATE, P["bg"]),
                 ("update ready", _BTN_UPDATE_AVAILABLE, P["bg"]),
                 ("tooltip", P["text"], P["surface"]),
                 # hover and pressed states: what the label sits on then
                 ("secondary hovered", P["sec_text"], P["sec_hi"]),
                 ("update hovered", P["muted"], P["surface"]),
                 ("up to date hovered", _BTN_UP_TO_DATE, P["surface"]),
                 ("update ready hovered", _BTN_UPDATE_AVAILABLE, P["surface"]),
                 ("limited row", P["row_limited"], P["surface"]),
                 ("covered row", P["row_covered"], P["surface"])]
        for name, fg, bg in pairs:
            fg = "#" + "".join(c * 2 for c in fg[1:]) if len(fg) == 4 else fg
            ratio = _contrast(fg, bg)
            self.assertGreaterEqual(ratio, 4.5, "%s is %.2f:1" % (name, ratio))

    def test_the_helper_agrees_with_known_values(self):
        # Guards the maths itself. Black-on-white (21:1) and white-on-white (1:1) are
        # not enough on their own — any monotonic luminance passes both, including one
        # with the sRGB gamma decode dropped, which would then measure the real tints
        # at half their contrast and send someone darkening a colour that was fine.
        # #767676 on white is the published borderline AA grey, and it only lands on
        # 4.54 with the decode in place.
        self.assertEqual(round(_contrast("#000000", "#ffffff")), 21)
        self.assertEqual(round(_contrast("#ffffff", "#ffffff")), 1)
        self.assertEqual(round(_contrast("#767676", "#ffffff"), 2), 4.54)


class TestMarkAndToneAgree(unittest.TestCase):
    """A row's text and its colour are two views of one decision, so they can never
    disagree. Identical text under identical conditions has to carry identical colour;
    the moment it doesn't, the panel is asking the user to read a meaning into hue
    alone — which is how a model cap came to look exactly like a session the watch
    resumes, one amber and one green, with no legend anywhere in the window.

    Only the gated mode is swept: with the gate off the panel makes no limit claim and
    colours nothing, so there is no pairing to keep honest."""

    NOW = utc(2026, 8, 5, 6)

    def _states(self):
        resets = (self.NOW + timedelta(hours=2),              # reset still ahead
                  self.NOW - timedelta(minutes=1),            # reset just arrived
                  self.NOW - limits.RESUME_WINDOW - timedelta(hours=1),  # aged out
                  None)                                       # no time in the text
        out = [limits.UNKNOWN, limits.NOT_LIMITED, limits.FRESH]
        # `limited` and `known` are swept too, not pinned to True. Hardcoding them is
        # how a mark that tested `kind == "model"` while its tone tested `capped`
        # (which also requires known and limited) could disagree without this sweep
        # ever seeing it: an unlimited state carrying kind="model" rendered the row
        # text "model limit" with no tint, beside a real cap painted amber.
        for kind in ("session", "weekly", "model", "limit"):
            for reset in resets:
                for known in (True, False):
                    for limited in (True, False):
                        out.append(limits.LimitState(known=known, limited=limited,
                                                     kind=kind, reset_at=reset))
        return out

    def test_identical_marks_never_carry_different_colours(self):
        seen = {}
        for state in self._states():
            for watching in (False, True):
                mark = instance_mark(state, now=self.NOW, watching=watching, gated=True)
                tone = instance_tone(state, now=self.NOW, watching=watching, gated=True)
                first = seen.setdefault((mark, watching), tone)
                self.assertEqual(
                    first, tone,
                    "%r is painted %r on one row and %r on another" % (mark, first, tone))

    def test_every_coloured_row_says_something_about_a_limit(self):
        # the other half of the pairing: a colour with a mark that doesn't mention a
        # limit would be a tint the user cannot account for.
        for state in self._states():
            for watching in (False, True):
                tone = instance_tone(state, now=self.NOW, watching=watching, gated=True)
                if tone is None:
                    continue
                mark = instance_mark(state, now=self.NOW, watching=watching, gated=True)
                # Explicit prefixes, not a substring sweep: "limit" is a substring
                # of "not limited", so `"limit" in mark` waved through the very row
                # this exists to catch — the plain one, painted for no stated reason.
                explains = ("limit spent", "-> will continue", "waits for ",
                            "model cap ", "model limit")
                self.assertTrue(
                    mark.startswith(explains),
                    "row painted %r reads %r, which says nothing about a limit"
                    % (tone, mark))


class TestInstanceTone(unittest.TestCase):
    """Which rows the panel paints, and what the colour promises.

    A session Claude cut off is the only row in the list that means work is
    STOPPED, and among identical mono rows it read exactly like an idle one. The
    colour is the signal, so it has to be wrong in neither direction: silent about
    a paused session, or claiming one is handled when nothing will resume it.
    """

    NOW = utc(2026, 8, 5, 6)

    def _limited(self, **kw):
        kw.setdefault("kind", "session")
        kw.setdefault("reset_at", self.NOW - timedelta(minutes=1))
        return limits.LimitState(known=True, limited=True, **kw)

    def _tone(self, state, *, watching, gated=True):
        return instance_tone(state, now=self.NOW, watching=watching, gated=gated)

    def test_a_paused_session_is_marked_while_nothing_is_watching(self):
        self.assertEqual(self._tone(self._limited(), watching=False), ROW_LIMITED)

    def test_the_same_row_reads_as_handled_once_watching(self):
        # the reinforcement pressing the button has to produce: same rows, covered.
        self.assertEqual(self._tone(self._limited(), watching=True), ROW_COVERED)

    def test_a_session_still_waiting_for_its_reset_is_marked_too(self):
        # its work is stopped now, whatever its reset clock says — that is what the
        # colour reports, and the watch will resume it when that reset lands.
        waiting = self._limited(reset_at=self.NOW + timedelta(hours=2))
        self.assertEqual(self._tone(waiting, watching=False), ROW_LIMITED)
        self.assertEqual(self._tone(waiting, watching=True), ROW_COVERED)

    def test_a_model_cap_is_never_painted_as_handled(self):
        # `continue` cannot buy credits or switch models, so watching changes nothing
        # for this row — painting it like the covered ones would be a lie.
        cap = self._limited(kind="model")
        self.assertEqual(self._tone(cap, watching=False), ROW_LIMITED)
        self.assertEqual(self._tone(cap, watching=True), ROW_LIMITED)

    def test_an_abandoned_limit_is_not_marked_at_all(self):
        # older than the resume window: an abandoned session rather than a paused
        # one, and the watcher leaves it alone — the colour must not claim otherwise.
        stale = self._limited(reset_at=self.NOW - limits.RESUME_WINDOW - timedelta(hours=1))
        self.assertIsNone(self._tone(stale, watching=False))
        self.assertIsNone(self._tone(stale, watching=True))

    def test_running_sessions_are_left_plain(self):
        for state in (limits.NOT_LIMITED, limits.FRESH, limits.UNKNOWN, None):
            self.assertIsNone(self._tone(state, watching=True), state)

    def test_nothing_is_coloured_with_the_gate_off(self):
        # the gate is what reads limit state; with it off the panel makes no limit
        # claim about any row, so it must not colour one either.
        self.assertIsNone(self._tone(self._limited(), watching=True, gated=False))
        self.assertIsNone(self._tone(None, watching=True, gated=False))


class TestInstanceRows(unittest.TestCase):
    """The panel as (text, tone) rows — the form the per-row labels render."""

    NOW = utc(2026, 8, 5, 6)
    A = "D:\\a"
    B = "D:\\b"

    def _states(self):
        return {self.A: limits.LimitState(known=True, limited=True, kind="session",
                                          reset_at=self.NOW - timedelta(minutes=1)),
                self.B: limits.NOT_LIMITED}

    def _instances(self):
        return [("claude", "1", self.A), ("claude", "2", self.B)]

    def test_only_the_limited_row_carries_a_tone(self):
        rows = instance_rows(self._instances(), "", watching=False,
                             states=self._states(), now=self.NOW)
        self.assertEqual([tone for _, tone in rows], [None, ROW_LIMITED, None])

    def test_watching_turns_that_row_covered_and_leaves_the_rest(self):
        rows = instance_rows(self._instances(), "", watching=True,
                             states=self._states(), now=self.NOW)
        self.assertEqual([tone for _, tone in rows], [None, ROW_COVERED, None])

    def test_the_header_and_overflow_rows_stay_plain(self):
        many = [("claude", str(i), self.A) for i in range(_MAX_SESSIONS_SHOWN + 3)]
        rows = instance_rows(many, "", states=None, now=self.NOW)
        self.assertIsNone(rows[0][1])
        self.assertIn("...and 3 more", rows[-1][0])
        self.assertIsNone(rows[-1][1])

    def test_a_skipped_row_is_never_coloured(self):
        # skip_dirs is standing config: that session is deliberately not taken care
        # of, and the colour is reserved for the ones that are.
        cwd = "D:\\x\\HRManager"
        rows = instance_rows([("claude", "1", cwd)], "", watching=True,
                             skip_dirs=["HRManager"],
                             states={cwd: limits.LimitState(known=True, limited=True,
                                                            kind="session")},
                             now=self.NOW)
        self.assertIn("skipped", rows[1][0])
        self.assertIsNone(rows[1][1])

    def test_text_matches_the_plain_string_form(self):
        # format_instances is the join of these rows: one row layout, not two that
        # can drift apart.
        rows = instance_rows(self._instances(), "", watching=True,
                             states=self._states(), now=self.NOW)
        self.assertEqual("\n".join(text for text, _ in rows),
                         format_instances(self._instances(), "", watching=True,
                                          states=self._states(), now=self.NOW))

    def test_the_unavailable_and_empty_panels_are_single_plain_rows(self):
        self.assertEqual(instance_rows(None, ""), [("Claude instances: checking\u2026", None)])
        self.assertEqual(instance_rows([], ""), [("Claude instances: none running", None)])


class TestLimitModeSwitch(unittest.TestCase):
    """The mode switch has to be reachable from the GUI, which is the only
    interface most people use. Built as a CLI flag alone it was, in practice, not
    a switch at all: there is no config file on a default install, so the window
    was hard-wired to the gated mode."""

    def test_hint_names_who_gets_typed_into_in_each_mode(self):
        gated = limit_mode_hint(True)
        every = limit_mode_hint(False)
        self.assertIn("cut off", gated)
        self.assertIn("every running Claude session", every)
        self.assertNotEqual(gated, every)

    def test_hint_uses_the_configured_text(self):
        self.assertIn("resume", limit_mode_hint(False, "resume"))

    def test_a_long_configured_prompt_does_not_stretch_the_hint(self):
        # The hint is laid out ahead of the switch, so its height must be bounded.
        for gated in (True, False):
            with self.subTest(gated=gated):
                hint = limit_mode_hint(gated, "carry on with the plan\n" * 100)
                self.assertLess(len(hint), 220)
                self.assertNotIn("\n", hint)
                self.assertIn("carry on with the plan", hint)

    def test_switch_is_locked_while_watching(self):
        # settings apply at start — same rule as the "Fire at" field
        self.assertFalse(limit_mode_enabled(watching=True))
        self.assertTrue(limit_mode_enabled(watching=False))

    def test_switch_stays_usable_after_a_quota_run(self):
        # It was also gated on watch_mode["quota"], which is set when a watch starts
        # and never cleared when it stops — so one quota run left the switch dead
        # for the life of the window. While idle, both buttons are available and the
        # setting is live.
        self.assertTrue(limit_mode_enabled(watching=False))

    def test_the_gated_hint_promises_only_what_the_transcripts_can_tell(self):
        # it promised that only a session cut off gets the text and a finished one is
        # left alone, which sessions sharing a transcript folder, and the broadcast
        # modes, can't keep
        gated = limit_mode_hint(True)
        self.assertNotIn("left alone", gated)
        self.assertIn("depends on the mode (How it works)", gated)
        # in "How it works" itself it doesn't point at "How it works"
        self.assertNotIn("(How it works)", how_it_works(Config(keystroke_all=True), True))

    def test_how_it_works_says_how_finely_each_mode_tells_sessions_apart(self):
        with mock.patch("claude_continue.osenv.detect", return_value="windows"):
            text = how_it_works(Config(keystroke_all=True), True)
            self.assertIn("recorded for its working folder", text)
            self.assertIn("give the same transcript folder name", text)
            self.assertIn("resumed by hand reads as cut off", text)
            self.assertIn("reset time can't be read counts as reset, unless it is a model's "
                          "cap", text)
            # tmux runs first, with the gate for any session (action._resume)
            self.assertIn("can't tell sessions apart",
                          how_it_works(Config(keystroke_all=True, tmux=True), True))
            self.assertIn("can't tell sessions apart",
                          how_it_works(Config(keystroke=True), True))
        with mock.patch("claude_continue.osenv.detect", return_value="macos"):
            text = how_it_works(Config(), True)
            self.assertIn("can't tell sessions apart", text)
            self.assertNotIn("recorded for its working folder", text)
            self.assertIn("can't tell sessions apart", how_it_works(Config(tmux=True), True))
        with mock.patch("claude_continue.osenv.detect", return_value="wsl"):
            self.assertIn("can't tell sessions apart",
                          how_it_works(Config(keystroke=True), True))
        # exec runs before any gate: the switch does nothing there
        text = how_it_works(Config(exec_cmd="x"), True)
        self.assertNotIn("tell sessions apart", text)
        self.assertIn("changes nothing that is sent here", text)
        self.assertIn("again (up to the retry limit) when no new usage window shows", text)
        # the switch's tooltip says the same, not a gate that isn't asked
        for on in (True, False):
            tip = limit_mode_hint(on, exec_cmd="x")
            self.assertIn("changes nothing that is sent", tip)
            self.assertIn("again if no new usage window shows", tip)
            self.assertNotIn("session", tip)
        self.assertIn("up to that command", text)  # it may type into a terminal itself
        self.assertNotIn("types into no terminal", text.split("\n\n")[1])
        self.assertNotIn("When off", text)

    def test_a_failed_save_is_reported_in_the_hint_not_the_shared_note(self):
        # refresh() rewrites the shared note line every second, so a warning put
        # there would be gone before it could be read.
        self.assertIn("couldn", limit_mode_hint(True, save_failed=True))
        self.assertNotIn("couldn", limit_mode_hint(True))
        # the mode is still described alongside the failure
        self.assertIn("cut off", limit_mode_hint(True, save_failed=True))

    def test_explanation_tracks_the_switch(self):
        with _ForcePlatform("windows"):
            every = watch_explanation(Config(keystroke_all=True, require_limit=False))
            gated = watch_explanation(Config(keystroke_all=True, require_limit=True))
        self.assertIn("every running Claude session", every)
        self.assertIn("actually hit their limit", gated)
        self.assertNotIn("every running Claude session", gated)


class TestWatchingNote(unittest.TestCase):
    def test_nothing_to_show(self):
        self.assertEqual(watching_note(None, None, 0), ("", None))

    def test_fired_only_is_green_confirmation(self):
        fired = datetime(2026, 6, 16, 14, 30)
        text, color = watching_note(None, fired, 3)
        self.assertIn("last fired 14:30", text)
        self.assertIn("(3 total)", text)
        self.assertEqual(color, _NOTE_OK)

    def test_warning_newer_than_fire_wins(self):
        fired = datetime(2026, 6, 16, 14, 30)
        warn = (fired + timedelta(minutes=1), "fire failed: nothing attached")
        text, color = watching_note(warn, fired, 3)
        self.assertIn("⚠", text)
        self.assertIn("nothing attached", text)
        self.assertEqual(color, "#a00")

    def test_older_warning_does_not_mask_a_later_fire(self):
        fired = datetime(2026, 6, 16, 14, 30)
        warn = (fired - timedelta(minutes=1), "earlier hiccup")  # before the fire
        text, color = watching_note(warn, fired, 1)
        self.assertIn("last fired", text)
        self.assertEqual(color, _NOTE_OK)

    def test_warning_with_no_fire_shows(self):
        warn = (datetime(2026, 6, 16, 14, 30), "boom")
        text, color = watching_note(warn, None, 0)
        self.assertIn("boom", text)
        self.assertEqual(color, "#a00")


class TestShouldAnnotateContinue(unittest.TestCase):
    def test_only_when_watching_continue_all_and_not_quota(self):
        self.assertTrue(should_annotate_continue(True, False, True))

    def test_false_when_not_watching(self):
        self.assertFalse(should_annotate_continue(False, False, True))

    def test_false_in_quota_mode(self):
        # quota just opens a window; it does NOT continue the listed PIDs
        self.assertFalse(should_annotate_continue(True, True, True))

    def test_false_when_not_continue_all(self):
        self.assertFalse(should_annotate_continue(True, False, False))


class TestShouldAutoRecheck(unittest.TestCase):
    def test_first_check_always_allowed(self):
        self.assertTrue(should_auto_recheck(None, 1000.0))

    def test_debounced_within_interval(self):
        self.assertFalse(should_auto_recheck(1000.0, 1000.0 + 60, min_interval=120))

    def test_allowed_after_interval(self):
        self.assertTrue(should_auto_recheck(1000.0, 1000.0 + 120, min_interval=120))
        self.assertTrue(should_auto_recheck(1000.0, 1000.0 + 500, min_interval=120))


class TestUpdateButtonColor(unittest.TestCase):
    def test_available_is_green(self):
        info = UpdateInfo("0.5.0", "v0.6.0", True, "a.zip", "https://x")
        self.assertEqual(update_button_color(info, frozen=True), _BTN_UPDATE_AVAILABLE)

    def test_up_to_date_is_gray(self):
        info = UpdateInfo("0.5.0", "v0.5.0", False, None, None)
        self.assertEqual(update_button_color(info, frozen=True), _BTN_UP_TO_DATE)

    def test_source_install_is_gray(self):
        # newer exists but not installable from source -> gray, not green
        info = UpdateInfo("0.5.0", "v0.6.0", True, "a.zip", "https://x")
        self.assertEqual(update_button_color(info, frozen=False), _BTN_UP_TO_DATE)

    def test_error_or_unknown_is_none(self):
        self.assertIsNone(update_button_color(None, frozen=True))
        err = UpdateInfo("0.5.0", None, False, None, None, error="boom")
        self.assertIsNone(update_button_color(err, frozen=True))


class TestUpdateButtonLabel(unittest.TestCase):
    # macOS ignores button colour, so the label carries a colour glyph
    def test_available_shows_green_glyph(self):
        info = UpdateInfo("0.5.0", "v0.6.0", True, "a.zip", "https://x")
        self.assertIn("🟢", update_button_label(info, frozen=True))

    def test_up_to_date_shows_check(self):
        info = UpdateInfo("0.5.0", "v0.5.0", False, None, None)
        self.assertIn("✓", update_button_label(info, frozen=True))
        self.assertNotIn("🟢", update_button_label(info, frozen=True))

    def test_unknown_is_plain(self):
        self.assertEqual(update_button_label(None, frozen=True), "⟳  Update")
        err = UpdateInfo("0.5.0", None, False, None, None, error="boom")
        self.assertNotIn("🟢", update_button_label(err, frozen=True))

    def test_source_with_newer_is_not_green(self):
        # newer exists but not installable from source -> not the green glyph
        info = UpdateInfo("0.5.0", "v0.6.0", True, "a.zip", "https://x")
        self.assertNotIn("🟢", update_button_label(info, frozen=False))


class TestUpdateDecision(unittest.TestCase):
    def test_none_info(self):
        kind, _ = update_decision(None, frozen=True)
        self.assertEqual(kind, "none")

    def test_error_surfaced(self):
        info = UpdateInfo("0.3.0", None, False, None, None, error="boom")
        kind, msg = update_decision(info, frozen=True)
        self.assertEqual(kind, "none")
        self.assertIn("boom", msg)

    def test_up_to_date(self):
        info = UpdateInfo("0.3.0", "v0.3.0", False, None, None)
        kind, msg = update_decision(info, frozen=True)
        self.assertEqual(kind, "none")
        self.assertIn("up to date", msg)

    def test_source_install_points_to_git(self):
        info = UpdateInfo("0.3.0", "v0.4.0", True, "a.zip", "https://x")
        kind, msg = update_decision(info, frozen=False)
        self.assertEqual(kind, "none")
        self.assertIn("git pull", msg)

    def test_no_asset_for_platform(self):
        info = UpdateInfo("0.3.0", "v0.4.0", True, None, None)
        kind, msg = update_decision(info, frozen=True)
        self.assertEqual(kind, "none")
        self.assertIn("no build", msg)

    def test_prompts_when_upgradable(self):
        info = UpdateInfo("0.3.0", "v0.4.0", True, "a.zip", "https://x")
        kind, _ = update_decision(info, frozen=True)
        self.assertEqual(kind, "prompt")


def _local_raw(h, m=0):
    """A tz-aware UTC datetime whose LOCAL wall-clock is h:m — so the offset/field
    helpers (which call .astimezone()) are deterministic regardless of the test
    machine's timezone."""
    return datetime(2026, 6, 14, h, m).astimezone().astimezone(timezone.utc)


class TestOffsetFromClock(unittest.TestCase):
    def test_later_time_is_positive_offset(self):
        # estimate resets 17:00 local; the real reset is 17:42 -> +42m correction
        self.assertEqual(offset_from_clock(_local_raw(17, 0), 17, 42), 42 * 60)

    def test_earlier_time_is_negative_offset(self):
        self.assertEqual(offset_from_clock(_local_raw(17, 30), 17, 10), -20 * 60)

    def test_zero_when_equal(self):
        self.assertEqual(offset_from_clock(_local_raw(9, 0), 9, 0), 0)

    def test_wraps_to_nearest_across_midnight(self):
        # estimate 23:50; 00:10 means 20 min LATER (next day), not 23h40m earlier
        self.assertEqual(offset_from_clock(_local_raw(23, 50), 0, 10), 20 * 60)

    def test_wraps_backward_across_midnight(self):
        # estimate 00:05; 23:55 means 10 min EARLIER (previous day), not ~24h later
        self.assertEqual(offset_from_clock(_local_raw(0, 5), 23, 55), -10 * 60)


class TestFormatCountdown(unittest.TestCase):
    def test_hours_and_minutes(self):
        self.assertEqual(format_countdown(4 * 3600 + 27 * 60), "in 4h 27m")

    def test_minutes_are_padded_inside_the_hour_form(self):
        # "in 4h 05m", not "in 4h 5m": next to an hour the minutes read as a clock
        # component, and an unpadded one looks like a broken clock.
        self.assertEqual(format_countdown(4 * 3600 + 5 * 60), "in 4h 05m")

    def test_bare_minutes_are_not_padded(self):
        # no hour to line up with, so no padding — "in 9m" is how anyone says it.
        self.assertEqual(format_countdown(9 * 60), "in 9m")

    def test_under_an_hour_drops_the_hour(self):
        # "in 27m" beats "in 0h 27m" for the short waits people actually watch.
        self.assertEqual(format_countdown(27 * 60), "in 27m")

    def test_truncates_rather_than_rounds(self):
        # 4h 27m 59s is still 4h 27m — a countdown never shows a minute it hasn't
        # reached (rounding up would display a fire time one minute in the past).
        self.assertEqual(format_countdown(4 * 3600 + 27 * 60 + 59), "in 4h 27m")

    def test_last_minute_is_not_in_0m(self):
        self.assertEqual(format_countdown(59), "in under a minute")

    def test_arrived_and_past_both_read_as_due(self):
        # the ccusage estimate is often a few minutes early, so a fire time in the
        # past is normal — it must not render as a negative or a frozen "in 0h 00m".
        self.assertEqual(format_countdown(0), "due now")
        self.assertEqual(format_countdown(-90 * 60), "due now")


class TestFireView(unittest.TestCase):
    """The fire time block: (time, time left, hint)."""

    def test_no_countdown_while_the_watch_is_not_armed(self):
        # Polling, or between fires: nothing is scheduled for the shown time, so no
        # countdown, and the button and panel name no time.
        raw = _local_raw(17, 0)
        time_text, left, hint = fire_view(raw, 0, watching=True, armed=None,
                                          now=raw - timedelta(hours=1))
        self.assertEqual((left, hint), ("", HINT_NEXT_WINDOW))

    def test_no_countdown_to_a_typed_time_with_no_window_to_measure_it(self):
        time_text, left, hint = fire_view(None, 0, clock=(17, 42), source="none")
        self.assertEqual((time_text, left, hint), ("17:42", "", HINT_NO_WINDOW))

    def test_an_armed_watch_counts_down_whatever_the_windows_own_reading(self):
        # The window's ccusage call failing says nothing about the loop's armed time.
        now = datetime.now(timezone.utc)
        armed = now + timedelta(hours=1)
        _, left, _ = fire_view(None, 0, watching=True, armed=armed, clock=(1, 2),
                               source="unavailable", now=now)
        self.assertTrue(left.startswith("in "), left)

    def test_a_watch_that_cant_read_usage_says_so_not_a_window_action(self):
        # "At your next window" / "Opening a window now" while the loop polled
        # after a failed reading
        for quota in (False, True):
            self.assertEqual(fire_view(None, 0, watching=True, quota=quota, clock=(17, 42),
                                       source="unavailable")[2], HINT_UNKNOWN)
            self.assertEqual(fire_view(None, 0, watching=True, quota=quota,
                                       source="unavailable")[2], HINT_UNKNOWN)

    def test_no_countdown_to_a_typed_time_while_usage_cant_be_read(self):
        # The loop waits for a usage reading to measure the time against; a countdown
        # to it promised a send that never came.
        time_text, left, hint = fire_view(None, 0, clock=(17, 42), source="unavailable")
        self.assertEqual((time_text, left, hint), ("17:42", "", HINT_UNKNOWN))

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset to pin the timezone")
    def test_the_countdown_to_an_armed_time_is_real_time_across_spring_forward(self):
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            # A countdown is shown only to an armed watch (a typed time with no window
            # has none, test_no_countdown_to_a_typed_time_with_no_window_to_measure_it).
            # 02:00-02:59 are skipped that night: 03:30 EDT is one real hour after
            # 01:30 EST, though the wall clock moves two.
            now = datetime(2026, 3, 8, 1, 30).astimezone()
            armed = schedule.next_clock(now, 3, 30)
            left = fire_view(None, 0, watching=True, armed=armed, now=now)[1]
            self.assertEqual(left, "in 1h 00m")
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    def test_the_estimate(self):
        raw = _local_raw(17, 0)
        time_text, left, hint = fire_view(raw, 0, now=raw - timedelta(hours=2, minutes=9))
        self.assertEqual((time_text, left, hint), ("17:00", "in 2h 09m", HINT_ESTIMATE))

    def test_a_correction_is_the_users_time(self):
        raw = _local_raw(17, 0)
        time_text, _, hint = fire_view(raw, 42 * 60, now=raw - timedelta(hours=1))
        self.assertEqual((time_text, hint), ("17:42", HINT_SET))

    def test_a_negative_correction_crosses_the_hour(self):
        raw = _local_raw(17, 30)
        self.assertEqual(fire_view(raw, -20 * 60)[0], "17:10")

    def test_while_watching_it_shows_the_armed_instant(self):
        # the loop's own target (buffer, retries, re-arms), so the big time and the
        # countdown agree with what will happen
        raw = _local_raw(17, 0)
        armed = raw + timedelta(minutes=3)
        time_text, left, _ = fire_view(raw, 0, watching=True, armed=armed,
                                       now=armed - timedelta(minutes=30))
        self.assertEqual((time_text, left), (armed.astimezone().strftime("%H:%M"), "in 30m"))

    def test_a_time_typed_with_no_estimate_counts_down_to_its_next_occurrence(self):
        now = datetime.now(timezone.utc)
        at = (now + timedelta(hours=3)).astimezone()
        # Until usage is read there is nothing to measure it against: no countdown, so
        # no promise the estimate may yet refuse. An armed watch does count down.
        time_text, left, hint = fire_view(None, 0, clock=(at.hour, at.minute), now=now,
                                          source="checking")
        self.assertEqual((time_text, left, hint), (at.strftime("%H:%M"), "", HINT_CHECKING))
        _, left, _ = fire_view(None, 0, clock=(at.hour, at.minute), now=now,
                               source="checking", watching=True, armed=now + timedelta(hours=3))
        self.assertTrue(left.startswith("in 2h") or left.startswith("in 3h"), left)

    def test_why_there_is_no_time(self):
        # Each start used to say "waiting for an active window", even while ccusage
        # was still being asked or was missing altogether.
        self.assertEqual(fire_view(None, 0, source="checking"), ("", "", HINT_CHECKING))
        self.assertEqual(fire_view(None, 0, source="unavailable"), ("", "", HINT_UNKNOWN))
        self.assertEqual(fire_view(None, 0, source="none"), ("", "", HINT_NO_WINDOW))

    def test_watching_with_no_window_says_what_happens_next(self):
        self.assertEqual(fire_view(None, 0, watching=True)[2], HINT_NEXT_WINDOW)
        self.assertEqual(fire_view(None, 0, watching=True, quota=True)[2], HINT_OPENING)

    def test_a_kept_correction_is_said_so(self):
        # an emptied field right after Start otherwise reads as "my time vanished"
        self.assertIn("+42 min kept", fire_view(None, 42 * 60, watching=True)[2])
        self.assertIn("-20 min kept", fire_view(None, -20 * 60)[2])

    def test_a_passed_time_is_due_now(self):
        raw = _local_raw(17, 0)
        self.assertEqual(fire_view(raw, 0, now=raw + timedelta(minutes=5))[1], "due now")


class TestWatchCommands(unittest.TestCase):
    def _controller(self, watching):
        c = mock.Mock()
        c.is_watching.return_value = watching
        c.is_stopping.return_value = False
        return c

    def test_stop_watching_stops_either_kind_of_watch(self):
        # The panel's Stop had no command: pressing it left the watch running.
        for quota in (False, True):
            c = self._controller(True)
            watch_commands(c, {"quota": quota}, mock.Mock())["stop"]()
            c.request_stop.assert_called_once_with()

    def test_a_press_just_after_the_place_swapped_does_nothing(self):
        # Stop and the primary button share one place: the second click of a double
        # click on Stop landed on the primary button and started a new watch.
        self.assertFalse(swap_settled(10.0, 10.2))
        self.assertTrue(swap_settled(10.0, 10.5))
        start = mock.Mock()
        c = self._controller(False)
        cmds = watch_commands(c, {"quota": False}, start, ready=lambda: False)
        cmds["primary"]()
        cmds["quota"]()
        start.assert_not_called()
        # Stop is never held back: dropped, the watch would still send
        c = self._controller(True)
        watch_commands(c, {"quota": False}, start, ready=lambda: False)["stop"]()
        c.request_stop.assert_called_once_with()

    def test_stop_repaints_at_once(self):
        c, repaint = self._controller(True), mock.Mock()
        watch_commands(c, {"quota": False}, mock.Mock(), repaint=repaint)["stop"]()
        c.request_stop.assert_called_once_with()
        repaint.assert_called_once_with()

    def test_the_start_buttons_start_their_own_kind(self):
        start = mock.Mock()
        cmds = watch_commands(self._controller(False), {"quota": False}, start)
        cmds["primary"]()
        cmds["quota"]()
        self.assertEqual(start.call_args_list, [mock.call(quota=False), mock.call(quota=True)])


class TestTheLoopsCorrectionReachesTheWindow(unittest.TestCase):
    def test_taken_once(self):
        c = WatchController(runner=_blocking_runner)
        record = logging.LogRecord("x", logging.INFO, "f", 1, "settled", (), None)
        record.cc_settled_offset = 1500
        c._on_log(record)
        self.assertEqual(c.take_settled_offset(), 1500)
        self.assertIsNone(c.take_settled_offset())

    def test_only_a_fire_the_loop_armed_for_a_typed_time_is_the_users(self):
        # the window read the armed fire when it next looked: a declined fire could
        # re-arm on a session's stated reset first, and that was called the user's
        c = WatchController(runner=_blocking_runner)

        def log(msg, **extra):
            record = logging.LogRecord("x", logging.INFO, "f", 1, msg, (), None)
            for k, v in extra.items():
                setattr(record, k, v)
            c._on_log(record)
        late, later = utc(2026, 6, 15, 7, 1, 30), utc(2026, 6, 15, 9)
        log("armed", cc_fire_at=late, cc_typed_fire=True)
        log("settled", cc_settled_offset=0)
        log("nothing fired; next attempt")
        log("armed", cc_fire_at=later, cc_typed_fire=False)
        self.assertEqual(c.typed_fire(), late)


class TestUpdatePrompt(unittest.TestCase):
    def test_it_says_the_watch_stops(self):
        # An update restarted the app mid-watch and the firing was missed: the
        # question never said the watch would end.
        info = UpdateInfo("0.15.2", "v0.15.3", True, "u", "a")
        self.assertIn("stops the watch", update_prompt_text(info, watching=True))
        self.assertIn("press the wait button", update_prompt_text(info, watching=True))
        self.assertNotIn("watch", update_prompt_text(info, watching=False))


class TestUpdateWaitsForTheWatch(unittest.TestCase):
    """DECISION U3: an update restarts the app, which ends a running watch, and the
    fire due meanwhile was missed (2026-12-17). While a watch runs, it doesn't
    update."""

    def test_a_running_watch_holds_the_update(self):
        self.assertEqual(update_action("prompt", auto=False, watching=True), "wait")
        self.assertEqual(update_action("prompt", auto=False, watching=False), "ask")

    def test_a_background_check_or_no_install_only_reports(self):
        self.assertEqual(update_action("prompt", auto=True, watching=False), "report")
        self.assertEqual(update_action("none", auto=False, watching=True), "report")

    def test_no_watch_starts_once_the_update_is_installed(self):
        # "done" is set by the worker and handled on the next poll, half a second
        # later; a Start in between was stopped again by the restart.
        self.assertEqual(set(UPDATE_RESTARTING), {"applying", "done", "quitting"})
        for phase in UPDATE_RESTARTING:
            self.assertFalse(can_start_watch(phase), phase)
        for phase in ("idle", "checking", "checked", "prompting"):
            self.assertTrue(can_start_watch(phase), phase)
        # the note that says so replaces the idle one, within the same budget
        self.assertLessEqual(len(NOTE_UPDATING.split()), len(NOTE_IDLE.split()))

    def test_it_says_what_to_do(self):
        self.assertIn("Stop watching", UPDATE_WAITS_FOR_WATCH % "v0.16.0")


class TestWrappedLines(unittest.TestCase):
    def test_words_wrap_at_the_width_and_blank_lines_count(self):
        self.assertEqual(wrapped_lines("aaa bbb ccc", 8, len), 2)  # "aaa bbb" / "ccc"
        self.assertEqual(wrapped_lines("aaa\n\nbbb", 7, len), 3)

    def test_a_word_ending_on_the_edge_moves_down_as_in_tk(self):
        # Tk keeps a word with another after it only if a pixel is left after its
        # space: counted as fitting, the help was a row short and hid its last line
        self.assertEqual(wrapped_lines("aaa bbb ccc ddd", 7, len), 3)  # aaa/bbb/ccc ddd
        self.assertEqual(wrapped_lines("aaa bbb", 7, len), 1)  # the last word may touch

    def test_a_word_wider_than_the_line_fills_more_lines(self):
        # a long unspaced prompt (a URL) wraps between characters in Tk
        self.assertEqual(wrapped_lines("averylongword", 4, len), 4)
        self.assertEqual(wrapped_lines("go averylongword now", 4, len), 6)

    def test_a_wide_word_in_a_proportional_font_is_never_counted_short(self):
        # whole characters per line waste up to a character's width each: "aaaa"
        # (3 px each) at 5 px is one "a" a line in Tk, 4 lines, not 12 // 5 -> 3
        def measure(s):
            return sum(3 if c == "a" else 1 for c in s)
        self.assertEqual(wrapped_lines("aaaa", 5, measure), 4)


class TestHelpWindowX(unittest.TestCase):
    def test_kept_inside_the_work_area_on_both_sides(self):
        area = (0, 0, 1920, 1040)
        self.assertEqual(help_window_x(100, 520, area), 100)
        # main window at the right edge: the help ran off the screen
        self.assertEqual(help_window_x(1700, 520, area), 1400)
        self.assertEqual(help_window_x(-50, 520, area), 0)
        self.assertEqual(help_window_x(-1900, 520, (-1920, 0, 0, 1040)), -1900)


class TestHelpTextHeight(unittest.TestCase):
    def test_text_that_fits_shows_whole(self):
        self.assertEqual(help_text_height(30, 1080, 20, 200), (30, False))

    def test_text_taller_than_the_screen_scrolls(self):
        # one label packed whole: on a short screen the last paragraphs, the safety
        # ones among them, were out of reach
        self.assertEqual(help_text_height(60, 720, 20, 200), (26, True))
        self.assertEqual(help_text_height(60, 200, 20, 200), (5, True))  # never under 5


class TestDroppedFieldText(unittest.TestCase):
    def test_a_far_time_dropped_after_a_watch_shows_the_time_typed(self):
        # Typed 07:00, watched with a 90 s buffer (the field showed 07:01), stopped
        # with a 01:00 estimate: the error stood beside 07:01, a time never typed.
        self.assertEqual(self._text(current="07:01"), "07:00")

    def _text(self, pending=(7, 0), far=True, editing=False, bad=False, current="07:01"):
        return dropped_field_text(pending, far=far, editing=editing, bad=bad,
                                  current=current)

    def test_a_newer_entry_with_an_error_keeps_its_text(self):
        # 07:00 pending, then 07:99 typed and the focus moved: the estimate's arrival
        # put 07:00 back over it and changed the error
        self.assertIsNone(self._text(bad=True, current="07:99"))

    def test_a_field_being_edited_keeps_its_text(self):
        self.assertIsNone(self._text(editing=True))
        self.assertIsNone(self._text(pending=None))

    def test_only_a_time_dropped_as_far_is_put_back(self):
        # a pending time that settled leaves the field to the repaint
        self.assertIsNone(self._text(far=False))
        self.assertIsNone(self._text(current="07:00"))  # already says it


class TestWindowWords(unittest.TestCase):
    """What the window says: labels that say what a control does, and at most 25
    words of helper text in the main view."""

    def test_the_primary_label_says_it_waits_and_for_what(self):
        self.assertEqual(primary_label("09:21"), "Wait until 09:21, then continue")
        self.assertEqual(primary_label(""), "Wait for the reset, then continue")

    def test_a_time_already_passed_says_it_continues_now(self):
        # A correction kept from before (-30 min on a 14:00 estimate, at 13:45): the
        # field shows 13:30, due now. "Wait until 13:30" and "Sends nothing until
        # then" were false: the loop fires within seconds.
        now = datetime(2026, 6, 14, 13, 45, tzinfo=timezone.utc)
        shown, left, _hint = fire_view(now + timedelta(minutes=15), -30 * 60, now=now,
                                       source="ccusage")
        self.assertEqual(left, DUE_NOW)
        self.assertTrue(due_in_force(left, bad=False))
        self.assertFalse(due_in_force(left, bad=True))  # an error: nothing to start on
        self.assertEqual(primary_label(shown, due=True), "Continue in a moment")
        # a pin of the wording (it said "Sends at once.", which the loop's buffer
        # made untrue)
        self.assertEqual(NOTE_NOW, "The time shown has passed.")
        self.assertFalse(due_in_force(left, bad=False, in_force=False))
        # ahead of now, it still waits
        later = fire_view(now + timedelta(hours=1), 0, now=now, source="ccusage")
        self.assertNotEqual(later[1], DUE_NOW)

    def test_a_passed_time_not_in_force_is_refused_on_the_tick_without_a_commit(self):
        # Estimate 15:00; 14:50 typed (not in force: no Return) has come. The tick
        # says what Start would say, from the shown time, whatever the field holds
        # (an emptied field made the old commit-and-repaint recurse for good).
        raw = datetime(2026, 6, 14, 15, tzinfo=timezone.utc)
        at = raw - timedelta(minutes=10)
        shown = at.astimezone().strftime("%H:%M")
        self.assertEqual(refusal_on_tick(raw, shown, DUE_NOW, -600, 0, at + timedelta(seconds=5)),
                         (-600, HINT_PAST_TIME))
        # in the second before its minute the countdown already reads "due now", but
        # the moment hasn't come: nothing to refuse
        self.assertEqual(refusal_on_tick(raw, shown, DUE_NOW, -600, 0,
                                         at - timedelta(milliseconds=400)), (-600, None))
        # in force (Return, Start): its own rule, not refused
        self.assertEqual(refusal_on_tick(raw, shown, DUE_NOW, -600, -600,
                                         at + timedelta(seconds=5)), (-600, None))
        # not due, or no estimate: nothing
        self.assertEqual(refusal_on_tick(raw, shown, "in 5m", -600, 0, at), (-600, None))
        self.assertEqual(refusal_on_tick(None, shown, DUE_NOW, -600, 0, at), (-600, None))
        # a passed time with a later reading Start would move to: the move, no error
        with mock.patch.object(gui, "reset_commit_state", return_value=(3000, None, None)):
            self.assertEqual(refusal_on_tick(raw, shown, DUE_NOW, -600, 0,
                                             at + timedelta(seconds=5)), (3000, None))

    def test_while_watching_a_pending_typed_time_shows_where_it_settles(self):
        # 21:00 typed with no window, Start at 19:00; at 19:05 a window resetting at
        # 23:00 appears before the loop looks again: the field showed 23:00, the loop
        # fires at 21:00.
        now = datetime(2026, 6, 14, 19, 5).astimezone().astimezone(timezone.utc)
        reset = now + timedelta(hours=3, minutes=55)
        typed = (now + timedelta(hours=1, minutes=55)).astimezone()
        shown = fire_view(reset, 0, watching=True, now=now, source="ccusage",
                          clock=(typed.hour, typed.minute))[0]
        self.assertEqual(shown, typed.strftime("%H:%M"))
        # the instant the window kept wins over a re-derivation, as in the loop
        kept = now + timedelta(hours=1, minutes=55)
        with mock.patch.object(gui.schedule, "settle_typed_time", return_value=3600):
            self.assertEqual(fire_view(reset, 0, watching=True, now=now, source="ccusage",
                                       clock=(typed.hour, typed.minute), clock_at=kept)[0],
                             typed.strftime("%H:%M"))
            # and so does the field before Start
            self.assertEqual(_settle_clock(reset, 0, (typed.hour, typed.minute), now, kept),
                             (int((kept - reset).total_seconds()), None))
        # over five hours from the window: the loop fires at the estimate (T12)
        far = (reset + timedelta(hours=6)).astimezone()
        self.assertEqual(fire_view(reset, 600, watching=True, now=now, source="ccusage",
                                   clock=(far.hour, far.minute))[0],
                         reset.astimezone().strftime("%H:%M"))

    def test_the_watch_panel_shows_state_and_time(self):
        self.assertEqual(watch_panel_text(quota=False, time_text="09:21", stopping=False),
                         "Watching · continues at 09:21")
        self.assertIn("opens a usage window at 09:21",
                      watch_panel_text(quota=True, time_text="09:21", stopping=False))
        self.assertIn("next reset", watch_panel_text(quota=False, time_text="", stopping=False))
        self.assertIn("Stopping", watch_panel_text(quota=False, time_text="", stopping=True))

    def test_status_words(self):
        self.assertEqual(status_text(watching=False, stopping=False, error=False), "Not watching")
        self.assertEqual(status_text(watching=True, stopping=False, error=False), "Watching")
        self.assertEqual(status_text(watching=True, stopping=True, error=False), "Stopping…")
        self.assertEqual(status_text(watching=False, stopping=False, error=True), "Stopped")

    def test_the_helper_text_stays_within_25_words(self):
        # What the main view can show at once: the line under the time (any of its
        # hints, with a kept correction's suffix), the line under the switch when it
        # couldn't be saved, the note under the action, the session card's heading
        # and the update line. The longest of each must fit the budget together.
        # Status and error reports (a failed update, a watch warning) are the state,
        # not helper text, and are left out.
        def words(text):
            return len([w for w in text.split() if any(c.isalnum() for c in w)])

        hints = list(HELPER_LINES)
        for kwargs in ({}, {"watching": True}, {"watching": True, "quota": True}):
            hints.append(fire_view(None, 42 * 60, **kwargs)[2])  # "… · +42 min kept"
        update_lines = [update_decision(UpdateInfo("0.15.2", latest, newer, name, url),
                                        frozen=frozen)[1]
                        for latest, newer, name, url, frozen in (
                            ("v0.15.2", False, None, None, True),
                            ("v0.16.0", True, "a.zip", "u", False),
                            ("v0.16.0", True, None, None, True),
                            ("v0.16.0", True, "a.zip", "u", True))]
        update_lines += [UPDATE_LINE_READY % "v0.16.0", UPDATE_LINE_WAITS % "v0.16.0"]
        headings = [instance_rows(i, n)[0][0] for i, n in (
            (None, ""), (None, SESSIONS_NOT_LISTED), ([], ""))] + ["Claude instances (3):"]
        total = (max(words(h) for h in hints) + words(LIMIT_NOT_SAVED)
                 + max(words(NOTE_IDLE), words(NOTE_NOW))
                 + max(words(h) for h in headings) + max(words(u) for u in update_lines))
        self.assertLessEqual(total, 25)
        # and each is one short line, not a paragraph
        for line in hints + [LIMIT_NOT_SAVED, NOTE_IDLE]:
            self.assertLessEqual(words(line), 8, line)

    def test_how_it_works_describes_the_main_button_not_a_configured_quota_mode(self):
        # start_window in the config is the quota button's; the main button starts a
        # terminal watch, and the text must not say it touches no terminal.
        text = how_it_works(Config(keystroke_all=True, start_window=True), True)
        self.assertNotIn("headlessly (no terminals touched)", text.split("\n\n")[0])

    def test_how_it_works_says_when_the_config_decides_the_time(self):
        # "A time you typed is never continued before" is false with a negative
        # buffer or a fixed schedule; the text said it anyway
        plain = how_it_works(Config(keystroke_all=True), True)
        self.assertIn("never continued before", plain)
        for c in (Config(keystroke_all=True, buffer=-300),
                  Config(keystroke_all=True, at="09:00"),
                  Config(keystroke_all=True, every_hours=5)):
            text = how_it_works(c, True)
            self.assertNotIn("never continued before", text)
            self.assertNotIn("Nothing is typed into a terminal before", text)
            self.assertIn("CLAUDE_CONTINUE_ environment variable", text)
        self.assertIn("continues 5 min before", timing_explanation(Config(buffer=-300)))
        negative = timing_explanation(Config(buffer=-300))
        self.assertIn("within five hours of it", negative)
        self.assertIn("further from any window is still not", negative)
        self.assertIn("sessions start with no window",
                      timing_explanation(Config(buffer=-300), sessions_drive=True))

    def test_the_timing_explanation_names_the_buffer_in_force(self):
        # "a minute or two after it" was said whatever the buffer was
        self.assertIn("10 min after it", timing_explanation(Config(buffer=600)))
        self.assertIn("90 s after it", timing_explanation(Config(buffer=90)))
        self.assertIn("continues at the reset", timing_explanation(Config(buffer=0)))
        self.assertIn("sessions report their reset, it continues at the time shown",
                      timing_explanation(Config(buffer=90), sessions_drive=True))

    def test_the_sessions_path_is_described_only_where_the_watch_takes_it(self):
        # said for every platform and mode, though only Windows continue-all with the
        # limit gate on lets the sessions start a continue (watch._sessions_can_drive)
        for buffer in (90, -60):
            said = "sessions report their reset" if buffer >= 0 else "the sessions start"
            self.assertNotIn(said, timing_explanation(Config(buffer=buffer)))
            with mock.patch("claude_continue.osenv.detect", return_value="windows"):
                self.assertIn(said, how_it_works(Config(keystroke_all=True, buffer=buffer), True))
                # a configured start_window is the quota button's, not the main one's
                self.assertIn(said, how_it_works(Config(keystroke_all=True, start_window=True,
                                                        buffer=buffer), True))
                for c, gate in ((Config(keystroke_all=True, buffer=buffer), False),
                                (Config(keystroke_all=True, tmux=True, buffer=buffer), True),
                                (Config(keystroke=True, buffer=buffer), True)):
                    self.assertNotIn(said, how_it_works(c, gate))
            with mock.patch("claude_continue.osenv.detect", return_value="macos"):
                self.assertNotIn(said, how_it_works(Config(keystroke_all=True, buffer=buffer),
                                                    True))

    def test_how_it_works_carries_what_moved_out_of_the_window(self):
        text = how_it_works(Config(keystroke_all=True), True)
        self.assertIn("When you start watching", text)
        self.assertIn("Use estimate", text)
        self.assertIn("Keep a usage window open", text)


class TestOffsetFromClockInTheLocalZone(unittest.TestCase):
    """The tzset DST tests below are skipped on Windows; this one uses the machine's
    own zone, so the Fire at arithmetic is covered across a clock change there too."""

    def test_offset_is_real_elapsed_time_across_the_local_change(self):
        from test_schedule import _local_dst_change
        seam = _local_dst_change()
        if seam is None:
            self.skipTest("the local zone has no clock change")
        raw = seam - timedelta(hours=2)
        target = (seam + timedelta(hours=3)).astimezone()
        self.assertEqual(offset_from_clock(raw, target.hour, target.minute), 5 * 3600)


class TestOffsetFromClockDST(unittest.TestCase):
    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset to pin the timezone")
    def test_offset_is_real_elapsed_across_spring_forward(self):
        # The correction must be REAL elapsed seconds, not naive wall-clock delta:
        # building the target with .replace() on the estimate's fixed offset would be
        # an hour wrong across a DST seam. America/New_York springs 02:00->03:00 on
        # 2026-03-08, so 01:30 EST -> 03:30 EDT is only 1h of real time, not 2h.
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            raw = datetime(2026, 3, 8, 1, 30).astimezone().astimezone(timezone.utc)
            self.assertEqual(offset_from_clock(raw, 3, 30), 3600)  # 1h real, not 7200
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset to pin the timezone")
    def test_offset_is_real_elapsed_across_fall_back(self):
        # 2026-11-01 falls back 02:00->01:00; 00:30 EDT -> 03:30 EST is 4h of real time.
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            raw = datetime(2026, 11, 1, 0, 30).astimezone().astimezone(timezone.utc)
            self.assertEqual(offset_from_clock(raw, 3, 30), 4 * 3600)  # 4h real, not 3h
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset to pin the timezone")
    def test_fire_view_round_trips_across_spring_forward(self):
        # the display must mirror offset_from_clock's re-localization: a correction to
        # 03:30 across the seam must RENDER as "03:30", not "02:30" from a naive
        # fixed-offset add (which would then overwrite the user's typed value).
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            raw = datetime(2026, 3, 8, 1, 30).astimezone().astimezone(timezone.utc)
            entry = fire_view(raw, offset_from_clock(raw, 3, 30))[0]
            self.assertEqual(entry, "03:30")  # not "02:30"
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()


class TestResetControlsState(unittest.TestCase):
    def test_the_field_takes_a_time_at_every_start(self):
        # The cause of "Fire at isn't editable when I start the app": the field opened
        # only once ccusage had answered (seconds at every start), and never when
        # there was no window or no ccusage. It now opens whenever no watch runs.
        self.assertEqual(reset_controls_state(watching=False, offset=0), (True, False))

    def test_idle_with_a_correction_enables_both(self):
        self.assertEqual(reset_controls_state(watching=False, offset=42 * 60), (True, True))

    def test_a_time_waiting_for_an_estimate_can_be_dropped(self):
        self.assertEqual(reset_controls_state(watching=False, offset=0, pending=True),
                         (True, True))

    def test_watching_locks_everything(self):
        # settings apply at start, so the field + button are dead while watching
        self.assertEqual(reset_controls_state(watching=True, offset=42 * 60, pending=True),
                         (False, False))
        self.assertEqual(reset_controls_state(watching=True, offset=0, bad=True), (False, False))

    def test_an_entry_with_an_error_offers_the_way_back_to_the_estimate(self):
        # The estimate's own time, typed and passed, is refused, and offset 0 hid
        # "Use estimate"; it shows with the error, when there is an estimate.
        self.assertEqual(reset_controls_state(watching=False, offset=0, bad=True), (True, True))
        # with no estimate, there is nothing to go back to
        self.assertEqual(reset_controls_state(watching=False, offset=0, bad=True,
                                              estimate=False), (True, False))
        self.assertEqual(reset_controls_state(watching=False, offset=0), (True, False))


class TestTheTickOnTheNightTheClocksGoBack(unittest.TestCase):
    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset to pin the timezone")
    def test_a_passed_time_moves_to_its_second_reading(self):
        # New York, 2026-11-01: 01:30 comes twice (EDT, then EST). Estimate 01:10
        # EDT; 01:30 typed (not in force) is +20 min, the first 01:30, which has
        # just passed: the tick moves it to the second 01:30, as Start would
        # (through reset_commit_state's passed-time branch, settle_typed_time).
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            raw = datetime(2026, 11, 1, 5, 10, tzinfo=timezone.utc)      # 01:10 EDT
            first = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)    # 01:30 EDT
            second = datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc)   # 01:30 EST
            offset = int((first - raw).total_seconds())
            moved, error = refusal_on_tick(raw, "01:30", DUE_NOW, offset, 0,
                                           first + timedelta(seconds=5))
            self.assertIsNone(error)
            self.assertEqual(moved, int((second - raw).total_seconds()))
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()


class TestSettleClock(unittest.TestCase):
    def test_a_typed_time_becomes_an_offset_when_the_estimate_comes(self):
        raw = _local_raw(17, 0)
        self.assertEqual(settle_clock(raw, 0, (17, 42), raw - timedelta(hours=3)),
                         (42 * 60, None))

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset to pin the timezone")
    def test_a_time_in_the_skipped_hour_is_not_moved_earlier(self):
        # Helsinki skips 03:00-04:00 on 2027-03-28. Against a 02:50 EET estimate,
        # "03:30" is +40 min (04:30 summer time); the earlier reading, 02:30 EET, is
        # -20 min, before the estimate and an hour before the time asked.
        from claude_continue import schedule
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Helsinki"
        time.tzset()
        try:
            raw = datetime(2027, 3, 28, 0, 50, tzinfo=timezone.utc)   # 02:50 EET
            self.assertEqual(schedule.offset_from_clock(raw, 3, 30), 40 * 60)
            self.assertEqual(schedule.settle_typed_time(raw, 3, 30, raw - timedelta(hours=1)),
                             40 * 60)
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset to pin the timezone")
    def test_the_second_pass_through_a_repeated_hour_is_still_ahead(self):
        # New York falls back 02:00 -> 01:00 on 2026-11-01. At 01:10 EST (the second
        # pass), 01:30 EST is still ahead though 01:30 EDT has gone.
        from claude_continue import schedule
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            now = datetime(2026, 11, 1, 6, 10, tzinfo=timezone.utc)   # 01:10 EST
            raw = datetime(2026, 11, 1, 6, 20, tzinfo=timezone.utc)   # 01:20 EST
            self.assertEqual(schedule.settle_typed_time(raw, 1, 30, now), 600)
            # and Start re-reads the shown 01:30 as the same instant, not the first
            # 01:30 an hour earlier (which is still ahead at 00:30 EDT)
            early = datetime(2026, 11, 1, 4, 30, tzinfo=timezone.utc)  # 00:30 EDT
            self.assertEqual(schedule.settle_typed_time(raw, 1, 30, early), 600)
            self.assertEqual(reset_commit_state(raw, "01:30", 600, now=early)[0], 600)
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    def test_a_typed_time_never_settles_into_the_past(self):
        # At 14:00, 13:00 typed (for tomorrow) measured against a 17:00 estimate: the
        # nearest 13:00 is today's, already gone, and a past target fires at once.
        raw = _local_raw(17, 0)
        now = raw - timedelta(hours=3)
        offset, clock = settle_clock(raw, 0, (13, 0), now)
        self.assertIsNone(clock)
        self.assertGreaterEqual(raw + timedelta(seconds=offset), now)

    def test_a_typed_time_far_from_the_window_keeps_the_estimate(self):
        # 08:00 typed at 14:00 (meaning tomorrow), then a 19:00 window: -11 h today is
        # past, +13 h tomorrow is no correction of this window. The estimate stands,
        # not a correction left from before (-4 h would make it past again).
        raw = _local_raw(19, 0)
        self.assertEqual(settle_clock(raw, -4 * 3600, (8, 0), raw - timedelta(hours=5)),
                         (0, None))

    def test_unchanged_while_there_is_no_estimate(self):
        self.assertEqual(settle_clock(None, 0, (17, 42)), (0, (17, 42)))
        self.assertEqual(settle_clock(_local_raw(17, 0), 600, None), (600, None))


class TestPickFamily(unittest.TestCase):
    def test_picks_first_installed_preferred(self):
        avail = {"Consolas", "Arial", "Segoe UI"}
        self.assertEqual(_pick_family(avail, ("Segoe UI", "Arial"), "Fallback"), "Segoe UI")

    def test_skips_missing_and_takes_next_preferred(self):
        avail = {"Arial"}
        self.assertEqual(_pick_family(avail, ("Segoe UI", "Arial"), "Fallback"), "Arial")

    def test_falls_back_when_none_installed(self):
        # graceful fallback: no preferred family present -> Tk's own default family
        self.assertEqual(_pick_family(set(), ("Segoe UI", "Arial"), "TkDefault"), "TkDefault")


class TestParseResetInput(unittest.TestCase):
    def test_no_estimate_yet_is_a_noop(self):
        # raw None -> (None, None): nothing to correct against, leave the field as-is
        self.assertEqual(parse_reset_input(None, "17:42"), (None, None))

    def test_empty_field_is_a_noop_not_a_clear(self):
        # empty (or whitespace) -> (None, None): a blur/alt-tab mid-edit must NOT wipe
        # a good correction; clearing is the explicit "use estimate" button instead.
        self.assertEqual(parse_reset_input(_local_raw(17, 0), ""), (None, None))
        self.assertEqual(parse_reset_input(_local_raw(17, 0), "   "), (None, None))

    def test_valid_time_parses_to_signed_offset(self):
        offset, error = parse_reset_input(_local_raw(17, 0), "17:42")
        self.assertEqual(offset, 42 * 60)
        self.assertIsNone(error)

    def test_valid_earlier_time_is_negative(self):
        offset, error = parse_reset_input(_local_raw(17, 30), "17:10")
        self.assertEqual(offset, -20 * 60)
        self.assertIsNone(error)

    def test_invalid_time_returns_error_not_offset(self):
        for bad in ["nope", "25:00", "9", "17:99", "1742"]:
            offset, error = parse_reset_input(_local_raw(17, 0), bad)
            self.assertIsNone(offset, bad)
            self.assertIsNotNone(error, bad)


class TestResetCommitState(unittest.TestCase):
    def test_valid_sets_new_offset_no_error(self):
        self.assertEqual(reset_commit_state(_local_raw(17, 0), "17:42", 0), (42 * 60, None, None))

    def test_invalid_keeps_offset_and_reports_error(self):
        # a bad time keeps the current offset (doesn't wipe a good correction) and
        # surfaces the error message that blocks starting.
        offset, clock, error = reset_commit_state(_local_raw(17, 0), "99:99", 1234)
        self.assertEqual((offset, clock), (1234, None))
        self.assertIsNotNone(error)

    def test_empty_field_clears_error_and_keeps_offset(self):
        # clearing the field after a typo must NOT carry a stale error (which would
        # dead-end the Start button) — it's a clean no-op.
        self.assertEqual(reset_commit_state(_local_raw(17, 0), "", 1234), (1234, None, None))
        self.assertEqual(reset_commit_state(None, " ", 0, (9, 5)), (0, (9, 5), None))

    def test_a_time_already_passed_is_not_taken(self):
        # At 14:00 against a 17:00 estimate, 13:00 is past: a -4 h correction fired
        # at once while the button said "Wait until 13:00".
        raw = _local_raw(17, 0)
        now = raw - timedelta(hours=3)
        offset, clock, error = reset_commit_state(raw, "13:00", 600, now=now)
        self.assertEqual((offset, clock, error), (600, None, HINT_PAST_TIME))
        # just after midnight's estimate, the next 00:10 is the answer, not refused
        raw = _local_raw(23, 50)
        self.assertEqual(reset_commit_state(raw, "00:10", 0, now=raw - timedelta(hours=1))[0],
                         20 * 60)

    def test_a_kept_correction_whose_time_has_come_still_starts(self):
        # -1 h in force, estimate 14:00, field 13:00, Start at 13:30: re-committing
        # the shown time must not refuse it as past (it fires now, as it always did).
        raw = _local_raw(14, 0)
        now = raw - timedelta(minutes=30)
        self.assertEqual(reset_commit_state(raw, "13:00", -3600, now=now), (-3600, None, None))
        # but the same time typed anew, over another correction, is refused
        self.assertEqual(reset_commit_state(raw, "13:00", 0, now=now)[2], HINT_PAST_TIME)

    def test_only_an_action_that_settles_the_field_moves_what_is_in_force(self):
        # A key commits a half-typed value, and alt-tab or a closing dialog moves the
        # focus: neither may make that value the one later keys are measured from.
        for action in ("key", "focus"):
            self.assertEqual(field_anchor(action, -4 * 3600, 6 * 3600), 6 * 3600, action)
        for action in ("return", "start", "estimate", "settled"):
            self.assertEqual(field_anchor(action, -4 * 3600, 6 * 3600), -4 * 3600, action)

    def test_a_time_settled_under_the_cursor_is_checked_again(self):
        # 23:00 typed at 10:00, cursor still in the field; a 15:00 estimate drops it
        # for the estimate. The field kept saying 23:00 while the button said 15:00.
        self.assertTrue(recheck_field((23, 0), None, focused=True))
        self.assertFalse(recheck_field((23, 0), None, focused=False))  # repainted
        self.assertFalse(recheck_field(None, None, focused=True))
        self.assertFalse(recheck_field((23, 0), (23, 0), focused=True))  # still pending

    def test_what_happens_to_a_typed_time_once_it_has_passed(self):
        at = datetime(2026, 6, 14, 8, tzinfo=timezone.utc)
        before, after = at - timedelta(minutes=1), at + timedelta(minutes=2)

        def fate(now, *, bad=False, focused=False):
            return typed_time_fate(bad, (8, 0), at, now, focused=focused)

        self.assertEqual(fate(before), "keep")
        self.assertEqual(fate(before, bad=True, focused=True), "keep")
        self.assertEqual(fate(after), "drop")                    # repainted
        self.assertEqual(fate(after, focused=True), "refuse")    # text kept, error
        # a time kept behind an entry with an error still goes once it passes (its
        # text and error stay); kept, it became tomorrow's correction
        self.assertEqual(fate(after, bad=True, focused=True), "drop")
        self.assertEqual(fate(after, bad=True), "drop")
        self.assertEqual(typed_time_fate(False, None, None, after, focused=False), "keep")

    def test_a_typed_time_means_its_nearest_occurrence(self):
        # No estimate: a time that came less than twelve hours ago has passed, and
        # is never read as the same time tomorrow (which nothing on screen shows,
        # and parked sessions would wait a day for).
        at = typed_instant((8, 0), None, None, datetime(2026, 6, 14, tzinfo=timezone.utc))
        self.assertEqual(commit_typed(0, (8, 0), None, None, at - timedelta(hours=2)),
                         (0, (8, 0), at, None, 0))
        for came in (timedelta(0), timedelta(seconds=5), timedelta(hours=11),
                     timedelta(hours=12) - timedelta(seconds=1)):
            self.assertEqual(commit_typed(0, (8, 0), None, None, at + came),
                             (0, None, None, HINT_PAST_TIME, 0), came)
        # twelve hours or more after it, 08:00 is as near ahead as behind: tomorrow's
        for came in (timedelta(hours=12), timedelta(hours=13)):
            self.assertEqual(commit_typed(0, (8, 0), None, None, at + came),
                             (0, (8, 0), at + timedelta(days=1), None, 0), came)
        self.assertEqual(commit_typed(5, None, None, None, at, 5), (5, None, None, None, 5))

    def test_a_refused_new_time_keeps_the_pending_one(self):
        # 11:00 pending; at 10:05 a half-typed 10:3 (10:03, passed) is refused: the
        # 11:00, its instant and the corrections stay, as for any refusal. Wiping
        # them let an emptied field start at once, before 11:00.
        eleven = typed_instant((11, 0), None, None, datetime(2026, 6, 14, tzinfo=timezone.utc))
        now = eleven - timedelta(minutes=55)
        self.assertEqual(commit_typed(1200, (10, 3), (11, 0), eleven, now, 1200),
                         (1200, (11, 0), eleven, HINT_PAST_TIME, 1200))

    def test_the_pending_time_passing_drops_it_and_the_correction_in_force(self):
        # Read again once its instant has passed: gone, with the correction and the
        # one in force, as the tick drops it (a kept anchor exempted a past time
        # typed later from refusal once an estimate came).
        at = typed_instant((11, 0), None, None, datetime(2026, 6, 14, tzinfo=timezone.utc))
        self.assertEqual(commit_typed(-7200, (11, 0), (11, 0), at,
                                      at + timedelta(seconds=1), -7200),
                         (0, None, None, HINT_PAST_TIME, 0))
        # not yet passed: kept, whatever the clock says of the reading
        self.assertEqual(commit_typed(-7200, (11, 0), (11, 0), at,
                                      at - timedelta(seconds=1), -7200),
                         (-7200, (11, 0), at, None, -7200))

    def test_retyping_a_time_after_it_passed_never_names_tomorrow(self):
        at = typed_instant((8, 0), None, None, datetime(2026, 6, 14, tzinfo=timezone.utc))
        # a typo fixed after it passed: the pending time's own instant is gone
        self.assertEqual(commit_typed(0, (8, 0), (8, 0), at, at + timedelta(minutes=2)),
                         (0, None, None, HINT_PAST_TIME, 0))
        # 08:00, then 08:01 before it, then 08:0 again just after 08:00
        typo = commit_typed(0, (8, 1), (8, 0), at, at - timedelta(seconds=2))
        self.assertEqual(typo, (0, (8, 1), at + timedelta(minutes=1), None, 0))
        self.assertEqual(commit_typed(0, (8, 0), (8, 1), typo[2], at + timedelta(seconds=5)),
                         (0, (8, 1), typo[2], HINT_PAST_TIME, 0))

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset to pin the timezone")
    def test_the_twelve_hours_are_counted_on_the_clock_across_a_change(self):
        # Helsinki, 2027. The evening before summer time (20:30 on 27 March), 08:45
        # came 11 h 45 min ago on the clock: refused, though tomorrow's is only
        # 11 h 15 min of real time away. At 15:40 that day 03:30 came 12 h 10 min
        # ago: tomorrow's (04:30, the hour skipped), though the wall reading of that
        # is 12 h 50 min ahead. The evening before winter time (21:30 on 30
        # October), 09:00 came 12 h 30 min ago: tomorrow's, though 12 h 30 min of
        # real time away.
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Helsinki"
        time.tzset()
        try:
            spring = datetime(2027, 3, 27, 18, 30, tzinfo=timezone.utc)   # 20:30 EET
            self.assertEqual(commit_typed(0, (8, 45), None, None, spring)[3], HINT_PAST_TIME)
            skip = datetime(2027, 3, 27, 13, 40, tzinfo=timezone.utc)     # 15:40 EET
            that_at = datetime(2027, 3, 28, 1, 30, tzinfo=timezone.utc)
            self.assertEqual(commit_typed(0, (3, 30), None, None, skip)[2], that_at)
            # the field repainted 04:30 for it, read back a minute later: the same
            # pending time, not a newly typed 04:30 that "came" 11 h ago
            self.assertEqual(commit_typed(0, (4, 30), (3, 30), that_at,
                                          skip + timedelta(minutes=1)),
                             (0, (4, 30), that_at, None, 0))
            autumn = datetime(2027, 10, 30, 18, 30, tzinfo=timezone.utc)  # 21:30 EEST
            self.assertIsNone(commit_typed(0, (9, 0), None, None, autumn)[3])
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()

    def test_a_typed_time_keeps_the_instant_it_named(self):
        # 08:00 typed at 06:00 names 08:00 today; Start re-reads the field at 08:10
        # and must not move it to tomorrow, so it is seen to have passed.
        now = datetime(2026, 6, 14, 6, tzinfo=timezone.utc)
        at = typed_instant((8, 0), None, None, now)
        self.assertEqual(typed_instant((8, 0), (8, 0), at, now + timedelta(hours=2, minutes=10)), at)
        self.assertTrue(typed_time_expired((8, 0), at, at + timedelta(minutes=10)))
        self.assertFalse(typed_time_expired((8, 0), at, at - timedelta(minutes=1)))
        # typed again, before it or after it: still today's, never moved a day on
        for when in (at - timedelta(minutes=5), at + timedelta(minutes=5)):
            self.assertEqual(typed_instant((8, 0), (8, 0), at, when), at)
        # once dropped (none pending), the same time typed afresh names the next one
        self.assertEqual(typed_instant((8, 0), None, None, at + timedelta(minutes=5)),
                         at + timedelta(days=1))
        # another time typed names its own next instant; none pending, none
        self.assertNotEqual(typed_instant((9, 0), (8, 0), at, now), at)
        self.assertIsNone(typed_instant(None, (8, 0), at, now))

    def test_a_settled_time_shows_the_wall_time_it_runs_at(self):
        # 03:30 typed on the night the clocks skip 03:00-04:00 runs at 04:30: the
        # field says so; the same time, or text that isn't a time, is left alone.
        self.assertEqual(settled_field_text("03:30", "04:30"), "04:30")
        self.assertEqual(settled_field_text("3:30", "03:30"), None)
        self.assertEqual(settled_field_text("03:3", "04:30"), None)  # still typing

    def test_a_time_the_window_settles_becomes_the_one_in_force(self):
        # -4 h in force, 16:00 typed before usage was read; at 14:00 a 17:00 estimate
        # settles it to -1 h. 13:00 typed then is past; measured from the old -4 h,
        # it passed as "already in force" and Start sent at once.
        raw = _local_raw(17, 0)
        now = raw - timedelta(hours=3)
        offset, clock, entered = settle_field(raw, -4 * 3600, (16, 0), -4 * 3600, now)
        self.assertEqual((offset, clock, entered), (-3600, None, -3600))
        self.assertEqual(reset_commit_state(raw, "13:00", offset, now=now, in_force=entered)[2],
                         HINT_PAST_TIME)
        # with nothing pending, the reference stays where it was
        self.assertEqual(settle_field(raw, -3600, None, 600, now)[2], 600)

    def test_the_far_check_measures_from_the_correction_in_force_on_entry(self):
        # +6 h in force, "16:00" shown; deleting the "1" commits 6:00 (-4 h) as a key
        # is released; typing it back must not be refused as far.
        raw = _local_raw(10, 0)
        self.assertEqual(reset_commit_state(raw, "16:00", -4 * 3600, in_force=6 * 3600),
                         (6 * 3600, None, None))

    def test_a_far_correction_already_in_force_is_not_refused_again(self):
        # reset_offset over 5 h from the config: the shown time is re-committed at
        # every Start, and refusing it blocked every start.
        raw = _local_raw(10, 0)
        self.assertEqual(reset_commit_state(raw, "16:00", 6 * 3600), (6 * 3600, None, None))

    def test_a_time_far_from_the_estimate_is_refused(self):
        # DECISION T12: 07:00 typed for 17:00 is a typo; kept, it would apply to every
        # later window too.
        offset, clock, error = reset_commit_state(_local_raw(17, 0), "07:00", 600)
        self.assertEqual((offset, clock, error), (600, None, HINT_FAR_TIME))
        self.assertEqual(reset_commit_state(_local_raw(17, 0), "21:30", 0)[0], 270 * 60)

    def test_a_time_typed_with_no_estimate_is_kept(self):
        # It used to be dropped: with ccusage still being asked, unavailable or
        # showing no window, a typed time went nowhere.
        self.assertEqual(reset_commit_state(None, "17:42", 555), (555, (17, 42), None))

    def test_an_invalid_time_with_no_estimate_is_still_an_error(self):
        offset, clock, error = reset_commit_state(None, "25:00", 0, (9, 5))
        self.assertEqual((offset, clock), (0, (9, 5)))
        self.assertIsNotNone(error)


class TestFittedGeometry(unittest.TestCase):
    """The window must open and stay big enough that the action buttons show."""

    AREA = (0, 0, 1920, 1040)

    def fit(self, need, seen=None, size=(470, 600), pos=(100, 100), area=AREA, chrome=(0, 0)):
        return fitted_geometry(need, seen, size, pos, area, chrome)

    def test_grows_to_content_taller_than_the_window(self):
        self.assertEqual(self.fit((432, 657)), (470, 657, 100, 100))

    def test_grows_to_content_wider_than_the_window(self):
        self.assertEqual(self.fit((532, 500)), (532, 600, 100, 100))

    def test_leaves_a_window_that_already_fits(self):
        self.assertIsNone(self.fit((432, 590)))

    def test_grows_again_when_the_content_grows_again(self):
        self.assertEqual(self.fit((532, 783), seen=(470, 657), size=(470, 657)),
                         (532, 783, 100, 100))

    def test_does_not_fight_a_window_the_user_shrank(self):
        self.assertIsNone(self.fit((532, 783), seen=(532, 783), size=(450, 590)))

    def test_growth_in_one_direction_leaves_the_other_as_the_user_set_it(self):
        self.assertEqual(self.fit((532, 800), seen=(532, 783), size=(450, 590)),
                         (450, 800, 100, 100))

    def test_moves_up_when_the_bottom_would_leave_the_screen(self):
        self.assertEqual(self.fit((470, 783), pos=(100, 500)), (470, 783, 100, 257))

    def test_leaves_room_for_the_title_bar_and_borders(self):
        self.assertEqual(self.fit((470, 783), pos=(100, 500), chrome=(16, 39)),
                         (470, 783, 100, 218))

    def test_moves_a_fitting_window_whose_bottom_is_already_off_screen(self):
        self.assertEqual(self.fit((470, 600), pos=(100, 900)), (470, 600, 100, 440))

    def test_moves_up_a_window_snapped_to_the_left_edge(self):
        # Windows reports x=-7 there (invisible resize border), not another monitor.
        self.assertEqual(self.fit((470, 783), pos=(-7, 516)), (470, 783, -7, 257))

    def test_moves_left_when_the_right_edge_would_leave_the_screen(self):
        self.assertEqual(self.fit((532, 600), pos=(1400, 100)), (532, 600, 1388, 100))

    def test_growing_taller_does_not_move_it_sideways(self):
        self.assertEqual(self.fit((532, 800), seen=(532, 783), size=(532, 783), pos=(1800, 100)),
                         (532, 800, 1800, 100))

    def test_caps_height_to_a_small_screen(self):
        self.assertEqual(self.fit((470, 961), area=(0, 0, 1366, 728), chrome=(16, 39)),
                         (470, 689, 100, 0))

    def test_stays_below_a_taskbar_docked_at_the_top(self):
        self.assertEqual(self.fit((470, 961), area=(0, 40, 1366, 768), chrome=(16, 39)),
                         (470, 689, 100, 40))

    def test_never_shrinks_a_window_already_taller_than_the_screen(self):
        self.assertEqual(self.fit((470, 961), size=(470, 740), area=(0, 0, 1366, 728)),
                         (470, 740, 100, 0))

    def test_fits_within_a_monitor_at_negative_coordinates(self):
        self.assertEqual(self.fit((470, 783), pos=(-900, 700), area=(-1920, 0, 0, 1040)),
                         (470, 783, -900, 257))


class TestOpeningSize(unittest.TestCase):
    def test_the_minimum_width_holds_the_widest_row_of_controls(self):
        # a fixed 450 px minimum let the footer's controls be cut at 200% scaling
        self.assertEqual(opening_size((900, 783), (0, 0, 1920, 1040), controls_w=760)[1],
                         (760, 420))
        self.assertEqual(opening_size((900, 783), (0, 0, 700, 1040), controls_w=760)[1][0],
                         700 - gui._HIDDEN_CHROME[0])  # never more than the screen
        self.assertEqual(opening_size((532, 783), (0, 0, 1920, 1040), controls_w=300)[1],
                         (450, 420))

    def test_opens_at_the_baseline_width_and_the_contents_height(self):
        # The height is what the content needs: a fixed 600 left an empty band under
        # the footer once the window said less.
        self.assertEqual(opening_size((432, 500), (0, 0, 1920, 1040)), ((500, 500), (450, 420)))

    def test_opens_big_enough_for_the_content(self):
        self.assertEqual(opening_size((532, 783), (0, 0, 1920, 1040)), ((532, 783), (450, 420)))

    def test_stays_inside_a_work_area_shorter_than_the_baseline(self):
        # 1366x768 at 150% scaling: the minimum must give way along with the size.
        self.assertEqual(opening_size((532, 783), (0, 0, 910, 480)), ((532, 432), (450, 420)))

    def test_stays_inside_a_narrow_work_area(self):
        self.assertEqual(opening_size((532, 600), (0, 40, 416, 1040)), ((400, 600), (400, 420)))

    def test_measured_borders_larger_than_the_estimate_shrink_it(self):
        self.assertEqual(opening_size((532, 783), (0, 0, 910, 480), chrome=(20, 60)),
                         ((532, 420), (450, 420)))

    def test_borders_not_reported_yet_do_not_use_up_their_room(self):
        # Some window managers report none until a moment after the window is shown.
        area = (0, 0, 910, 480)
        self.assertEqual(opening_size((532, 783), area, chrome=(0, 0)),
                         opening_size((532, 783), area))


class TestHeightToGive(unittest.TestCase):
    def test_nothing_is_taken_when_everything_fits(self):
        for deficit in (0, -50):
            with self.subTest(deficit=deficit):
                self.assertEqual(height_to_give([100, 200, 30], deficit), [0, 0, 0])

    def test_least_important_row_is_used_up_first(self):
        self.assertEqual(height_to_give([100, 200, 30], 60), [60, 0, 0])
        self.assertEqual(height_to_give([100, 200, 30], 250), [100, 150, 0])

    def test_never_takes_more_than_the_rows_have(self):
        self.assertEqual(height_to_give([100, 200, 30], 999), [100, 200, 30])


class TestCappedIn(unittest.TestCase):
    def test_remembers_a_screen_too_small_for_the_content(self):
        self.assertEqual(capped_in((532, 783), (0, 40, 910, 480)), (910, 440))

    def test_counts_the_title_bar_and_borders(self):
        self.assertEqual(capped_in((532, 783), (0, 0, 1366, 800), (16, 39)), (1366, 800))

    def test_none_when_the_content_fits(self):
        self.assertIsNone(capped_in((532, 783), (0, 0, 1920, 1040), (16, 39)))


class TestOpeningThenFirstFit(unittest.TestCase):
    def test_first_fit_does_not_take_back_the_room_left_for_the_borders(self):
        # fit_to_content passes the estimate until the window manager reports borders.
        area, need = (0, 0, 910, 480), (532, 783)
        size, _ = opening_size(need, area, chrome=_HIDDEN_CHROME)
        self.assertIsNone(fitted_geometry(need, None, size, (100, 0), area, _HIDDEN_CHROME))


class TestDialogText(unittest.TestCase):
    def test_ordinary_text_keeps_its_line_breaks(self):
        self.assertEqual(dialog_text("one\ntwo"), ("one\ntwo", False))

    def test_long_text_keeps_both_ends(self):
        out, cut = dialog_text("invalid command: " + "x" * 5000 + ": No closing quotation")
        self.assertLessEqual(len(out), _MAX_DIALOG_CHARS)
        self.assertTrue(out.startswith("invalid command: "))
        self.assertTrue(out.endswith(": No closing quotation"))
        self.assertIn("[…]", out)
        self.assertTrue(cut)

    def test_reports_a_cut_even_when_the_text_is_mostly_whitespace(self):
        self.assertTrue(dialog_text("a" * 350 + " " * 60 + "b" * 319)[1])

    def test_many_short_lines_are_joined(self):
        self.assertEqual(len(dialog_text("a\n" * 50)[0].splitlines()), 1)


class TestRecord(unittest.TestCase):
    def test_is_not_mistaken_for_a_fire_or_a_warning(self):
        c = WatchController(runner=_blocking_runner)
        c.record("Couldn't start: some long text")
        self.assertEqual(c.fires, 0)
        self.assertIsNone(c.last_warning)


class TestShrinkGaps(unittest.TestCase):
    GAPS = [16, 14, 16, 8, 12, 8, 20, 16]

    def test_untouched_while_there_is_room(self):
        for short in (0, -10):
            with self.subTest(short=short):
                self.assertEqual(shrink_gaps(self.GAPS, short), self.GAPS)

    def test_frees_at_least_what_is_missing(self):
        for short in range(1, sum(self.GAPS) + 1):
            gaps = shrink_gaps(self.GAPS, short)
            self.assertGreaterEqual(sum(self.GAPS) - sum(gaps), short)
            self.assertTrue(all(0 <= new <= old for new, old in zip(gaps, self.GAPS)))

    def test_bottoms_out_at_no_spacing(self):
        self.assertEqual(shrink_gaps(self.GAPS, 999), [0] * len(self.GAPS))


class TestFallbackArea(unittest.TestCase):
    SCREEN = (1920, 1080)

    def test_primary_screen_keeps_a_margin_at_top_and_bottom(self):
        for pos in ((100, 100), (-7, 516)):
            with self.subTest(pos=pos):
                self.assertEqual(fallback_area(pos, 470, self.SCREEN), (0, 40, 1920, 1040))

    def test_a_window_on_another_monitor_is_never_moved(self):
        # (1800, 700) straddles the edge with most of it on the second monitor.
        for pos in ((2200, 700), (1800, 700), (-900, 700), (100, -800)):
            with self.subTest(pos=pos):
                area = fallback_area(pos, 470, self.SCREEN)
                self.assertEqual(fitted_geometry((532, 783), None, (470, 600), pos, area),
                                 (532, 783) + pos)


class TestShortMessage(unittest.TestCase):
    def test_short_text_is_unchanged(self):
        self.assertEqual(short_message("⚠ fire failed"), "⚠ fire failed")

    def test_accepts_an_exception(self):
        self.assertEqual(short_message(ActionError("no target")), "no target")

    def test_long_multiline_output_is_flattened_and_cut(self):
        out = short_message("instance list failed (1):\n" + "At line:1 char:1\n" * 200)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertLessEqual(len(out), _MAX_MESSAGE_CHARS)
        self.assertTrue(out.startswith("instance list failed (1): At line"))
        self.assertTrue(out.endswith("…"))

    def test_is_shortened_tells_when_the_full_text_is_needed_elsewhere(self):
        for text, expected in (("x" * _MAX_MESSAGE_CHARS, False),
                               ("x" * (_MAX_MESSAGE_CHARS + 1), True),
                               ("two\nlines", False)):
            with self.subTest(length=len(text)):
                self.assertEqual(is_shortened(text), expected)
                self.assertEqual(short_message(text).endswith("…"), expected)


class TestBeginUpdateCheck(unittest.TestCase):
    def _upd(self, **kw):
        upd = {"phase": "idle", "info": None, "msg": "", "error": None, "auto": False,
               "failed": False}
        upd.update(kw)
        return upd

    def test_a_click_starts_a_manual_check_that_says_so(self):
        upd = self._upd()
        self.assertTrue(gui.begin_update_check(upd, auto=False, now=1000.0))
        self.assertEqual(upd["phase"], "checking")
        self.assertIn("checking", upd["msg"])

    def test_a_click_during_a_background_check_takes_it_over_visibly(self):
        upd = self._upd(phase="checking", auto=True, msg="")
        self.assertFalse(gui.begin_update_check(upd, auto=False, now=1000.0))
        self.assertFalse(upd["auto"])          # its answer will be shown
        self.assertIn("checking", upd["msg"])  # and the click is acknowledged now

    def test_a_background_check_never_wipes_a_failure(self):
        upd = self._upd(failed=True, msg="update failed: x")
        self.assertFalse(gui.begin_update_check(upd, auto=True, now=1e9))
        self.assertEqual(upd["msg"], "update failed: x")

    def test_background_checks_are_debounced(self):
        upd = self._upd()
        self.assertTrue(gui.begin_update_check(upd, auto=True, now=1000.0))
        upd["phase"] = "idle"
        self.assertFalse(gui.begin_update_check(upd, auto=True, now=1001.0))


class TestStartOnAUsedUpTime(unittest.TestCase):
    def test_a_refused_time_stops_the_start_too(self):
        # only "drop" stopped it; a refusal went on to a commit that could keep it
        self.assertEqual(start_blocked_by("drop"), "passed")
        self.assertEqual(start_blocked_by("refuse"), "field")
        self.assertIsNone(start_blocked_by("keep"))

    def test_a_pending_typed_time_is_not_read_again_against_a_new_estimate(self):
        # settle_field keeps the instant it named (a fall-back night's first 03:30);
        # read afresh, the second 03:30 nearer the estimate was taken
        self.assertFalse(recommit_on_estimate(True, True, False, pending=True))
        self.assertTrue(recommit_on_estimate(True, True, False, pending=False))
        self.assertFalse(recommit_on_estimate(False, True, False, pending=False))
        self.assertFalse(recommit_on_estimate(True, True, True, pending=False))


class TestTheUpdateLineFollowsTheWatch(unittest.TestCase):
    def test_ready_and_waits_swap_with_the_watch(self):
        ready, waits = gui.UPDATE_LINE_READY % "0.16.0", gui.UPDATE_LINE_WAITS % "0.16.0"
        self.assertEqual(gui.update_line(ready, True), waits)
        self.assertEqual(gui.update_line(waits, False), ready)
        self.assertEqual(gui.update_line(ready, False), ready)
        self.assertEqual(gui.update_line("up to date (v0.15.2)", True), "up to date (v0.15.2)")


class TestAFarTypedTimeIsNotDroppedSilently(unittest.TestCase):
    def test_a_far_pending_time_is_rechecked_wherever_the_cursor_is(self):
        # with the cursor elsewhere it became the estimate, with no word said
        now = utc(2026, 6, 14, 13)
        raw = utc(2026, 6, 14, 18)
        far_clock = utc(2026, 6, 15, 0).astimezone()
        clock = (far_clock.hour, far_clock.minute)
        self.assertTrue(gui.too_far_to_settle(raw, clock, now, utc(2026, 6, 15, 0)))
        near = utc(2026, 6, 14, 19).astimezone()
        self.assertFalse(gui.too_far_to_settle(raw, (near.hour, near.minute), now,
                                               utc(2026, 6, 14, 19)))
        self.assertTrue(gui.recheck_field(clock, None, focused=False, dropped=True))
        self.assertFalse(gui.recheck_field(clock, None, focused=False))

    def test_a_far_typed_time_armed_is_still_set_by_you_in_its_buffer(self):
        # the typed time is used up at its moment (settled 0), a buffer before the
        # fire: the hint said "Estimated from your usage" for that buffer
        # (by then the window it waited past has ended: no estimate)
        armed, now = utc(2026, 6, 15, 7, 1, 30), utc(2026, 6, 15, 7)
        hint = fire_view(None, 0, watching=True, armed=armed, now=now, source="none",
                         typed_armed=armed)[2]
        self.assertEqual(hint, gui.HINT_SET)
        # any other armed fire is not: a re-arm on a session's own stated reset
        self.assertEqual(fire_view(None, 0, watching=True, armed=armed, now=now,
                                   source="none")[2], gui.HINT_ESTIMATE)
        self.assertEqual(fire_view(None, 0, watching=True, armed=armed, now=now,
                                   source="none", typed_armed=utc(2026, 6, 14, 7))[2],
                         gui.HINT_ESTIMATE)

    def test_a_watch_shows_a_far_typed_time_it_waits_for(self):
        # it showed the estimate, hours before the time it now waits for
        now, raw, at = utc(2026, 6, 14, 20), utc(2026, 6, 15, 1), utc(2026, 6, 15, 7)
        local = at.astimezone()
        shown = fire_view(raw, 0, watching=True, clock=(local.hour, local.minute),
                          clock_at=at, now=now)[0]
        self.assertEqual(shown, local.strftime("%H:%M"))


class TestAPressIsTimedFromTheMouseDown(unittest.TestCase):
    def test_a_press_begun_within_the_guard_is_refused_though_let_go_after(self):
        # the guard measured the release (a click acts on it): a second click begun
        # 0.2 s after Stop's swap and let go at 0.6 s started a watch
        swapped = 100.0
        self.assertFalse(gui.swap_settled(swapped, gui.press_moment(100.2, 100.6)))
        self.assertTrue(gui.swap_settled(swapped, gui.press_moment(None, 100.6)))  # a key
        self.assertTrue(gui.swap_settled(swapped, gui.press_moment(90.0, 100.6)))  # stale


class TestTheTimeShownIsTheWatchsFloor(unittest.TestCase):
    def test_a_correction_gives_the_instant_shown(self):
        raw = utc(2026, 6, 14, 17)
        self.assertEqual(gui.shown_time(raw, 3600, None), utc(2026, 6, 14, 18))
        self.assertIsNone(gui.shown_time(raw, 0, (18, 0)))  # a typed time has its own
        self.assertIsNone(gui.shown_time(None, 0, None))


class TestFieldStateIsAppliedWithFocus(unittest.TestCase):
    def test_a_focused_field_locked_by_a_watch_is_opened_after_it(self):
        # the state was set only to a field without the keyboard: one that kept
        # focus through a watch stayed disabled after Stop
        self.assertEqual(gui.entry_state_change("disabled", True), "normal")
        self.assertEqual(gui.entry_state_change("normal", False), "disabled")
        self.assertIsNone(gui.entry_state_change("normal", True))


class TestNoStartDuringRemove(unittest.TestCase):
    def test_the_note_says_why_start_is_off_until_removes_outcome_is_shown(self):
        # the buttons are off in every phase but idle: a note that said "Sends
        # nothing until then" under them gave no reason
        for phase in ("removing", "error", "done_warn", "closing"):
            self.assertEqual(gui.idle_note_kind("idle", phase), "removing", phase)
            self.assertFalse(gui.can_start_watch("idle", phase), phase)
        self.assertEqual(gui.idle_note_kind("idle", "idle"), "idle")
        self.assertEqual(gui.idle_note_kind("applying", "idle"), "updating")

    def test_remove_is_said_over_a_watch_error_and_while_the_watch_stops(self):
        # the line was blank while the watch Remove stopped wound down, and an
        # error stayed over Remove's line
        self.assertEqual(gui.stopped_note(error=True, removing=True), "removing")
        self.assertEqual(gui.stopped_note(error=False, removing=True), "removing")
        self.assertEqual(gui.stopped_note(error=True, removing=False), "error")
        self.assertEqual(gui.stopped_note(error=False, removing=False), "")

    def test_painting_idle_says_remove_over_an_error_and_leaves_it_otherwise(self):
        # an early return on any error left it over Remove's line until a refresh
        self.assertEqual(gui.idle_line("removing", error=True), "removing")
        self.assertIsNone(gui.idle_line("idle", error=True))
        self.assertIsNone(gui.idle_line("updating", error=True))
        self.assertEqual(gui.idle_line("idle", error=False), "idle")
        self.assertEqual(gui.idle_line("removing", error=False), "removing")
        self.assertEqual(gui.idle_line("updating", error=False), "updating")

    def test_an_error_is_told_once_and_only_when_it_is_the_line_shown(self):
        # it was marked told while "Removing" stood in its place: a cut error
        # was then never shown in a dialog
        self.assertFalse(gui.tell_error_now("removing", None, "watch stopped: x"))
        self.assertTrue(gui.tell_error_now("error", None, "watch stopped: x"))
        self.assertFalse(gui.tell_error_now("error", "watch stopped: x", "watch stopped: x"))
        self.assertTrue(gui.tell_error_now("error", "watch stopped: old", "watch stopped: new"))
        self.assertFalse(gui.tell_error_now("removing", "watch stopped: x", "watch stopped: x"))

    def test_start_is_off_while_remove_runs(self):
        # Start was refused silently while the buttons looked ready
        self.assertTrue(gui.can_start_watch("idle"))
        self.assertFalse(gui.can_start_watch("idle", "removing"))
        self.assertFalse(gui.can_start_watch("idle", "error"))
        self.assertFalse(gui.can_start_watch("applying"))


class TestStartAndStopSafety(unittest.TestCase):
    def test_after_stop_the_keyboard_goes_to_the_field_not_the_main_button(self):
        # Space held on Stop autorepeats: on the main button, once the swap guard
        # lapsed, it started a new watch the user meant to stop.
        self.assertEqual(focus_after_swap(False), "field")
        self.assertEqual(focus_after_swap(True), "stop")

    def test_a_start_on_an_estimate_the_field_didnt_show_is_refused(self):
        a = datetime(2026, 12, 18, 17, 0, tzinfo=timezone.utc)
        self.assertTrue(estimate_moved_under(False, a, None))
        self.assertTrue(estimate_moved_under(False, a, a + timedelta(minutes=10)))
        self.assertFalse(estimate_moved_under(False, a, a))
        # what is typed in the field is read as typed, against the new one
        self.assertFalse(estimate_moved_under(True, a, None))

    def test_a_focused_field_not_edited_follows_the_estimate(self):
        # After Stop the cursor lands in the field: its 17:00 stayed while the
        # estimate moved to 19:00, and Start read it as a correction of -2 h.
        self.assertTrue(field_follows(True, "17:00", "17:00"))
        self.assertFalse(field_follows(True, "17:05", "17:00"))   # edited
        self.assertTrue(field_follows(False, "17:05", "17:00"))
        self.assertFalse(field_follows(True, "17:00", None))      # never painted

    def test_an_edit_cleared_back_is_still_an_edit(self):
        # select-all + Backspace before any estimate: "" equals the "" painted,
        # and the repaint put the old time back under the cursor
        self.assertFalse(field_follows(True, "", "", edited=True))
        self.assertTrue(field_follows(False, "", "", edited=True))  # cursor gone

    def test_the_estimate_is_applied_on_the_ui_thread_only(self):
        # The poll thread wrote reset_at while a Start press was being read: it
        # hands it over instead, applied between handlers.
        a = datetime(2026, 12, 18, 17, 0, tzinfo=timezone.utc)
        poll = {"reset_at": a, "note": "", "source": "window",
                "incoming": (None, "no active window yet", "none")}
        self.assertEqual(poll["reset_at"], a)  # untouched until applied
        self.assertTrue(apply_poll(poll))
        self.assertEqual((poll["reset_at"], poll["source"]), (None, "none"))
        self.assertNotIn("incoming", poll)
        self.assertFalse(apply_poll(poll))

    def test_the_poll_thread_hands_over_and_never_writes_the_estimate(self):
        a = datetime(2026, 12, 18, 17, 0, tzinfo=timezone.utc)
        b = a + timedelta(hours=1)
        poll = {"reset_at": a, "note": "", "source": "window"}
        hand_over(poll, lambda: type("Block", (), {"reset_at": b})())
        self.assertEqual(poll["reset_at"], a)          # untouched by the thread
        self.assertEqual(poll["incoming"][0], b)

        def fail():
            raise RuntimeError("ccusage")

        hand_over(poll, fail)
        self.assertEqual(poll["reset_at"], a)
        self.assertEqual(poll["incoming"], (None, "ccusage unavailable", "unavailable"))

    def test_a_field_with_an_error_is_read_as_typed(self):
        # nothing is painted over an error, so the guard would refuse every press
        self.assertTrue(field_edited(False, "17:3", "17:00", bad=True))
        self.assertFalse(field_edited(False, "17:00", "17:00", bad=False))
        self.assertTrue(field_edited(True, "17:05", "17:00", bad=False))

    def test_the_time_shown_read_back_keeps_its_offset(self):
        # Re-reading the field's own text moved it to the HH:MM nearest the
        # estimate: seconds dropped here; on the night the clocks go back, the
        # other 01:30.
        raw = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
        offset = 42 * 60 + 30
        shown = (raw + timedelta(seconds=offset)).astimezone().strftime("%H:%M")
        got = reset_commit_state(raw, shown, offset, None, raw - timedelta(hours=1))
        self.assertEqual(got[0], offset)

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset to pin the timezone")
    def test_a_settled_first_0130_stays_first_at_start(self):
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            raw = datetime(2026, 11, 1, 6, 45, tzinfo=timezone.utc)     # 01:45 EST
            first = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)   # 01:30 EDT
            offset = int((first - raw).total_seconds())
            got = reset_commit_state(raw, "01:30", offset, None,
                                     datetime(2026, 11, 1, 5, 0, tzinfo=timezone.utc),
                                     in_force=0)
            self.assertEqual(got[0], offset)
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()


if __name__ == "__main__":
    unittest.main()

