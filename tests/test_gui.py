import os
import shutil
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone

import _support  # noqa: F401
from _support import utc

from claude_continue import gui, limits, osenv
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
    format_reset_field,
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
                                 _MAX_MESSAGE_CHARS, _MAX_SESSIONS_SHOWN, _PALETTE, _pick_family)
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
        self.assertIn("left alone", gated)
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

    def test_a_failed_save_is_reported_in_the_hint_not_the_shared_note(self):
        # refresh() rewrites the shared note line every second, so a warning put
        # there would be gone before it could be read.
        self.assertIn("couldn", limit_mode_hint(True, save_failed=True))
        self.assertNotIn("couldn", limit_mode_hint(True))
        # the mode is still described alongside the failure
        self.assertIn("left alone", limit_mode_hint(True, save_failed=True))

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
        self.assertEqual(color, "#2a2")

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
        self.assertEqual(color, "#2a2")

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


class TestFormatResetField(unittest.TestCase):
    def test_none_waits_for_a_window(self):
        entry, hint = format_reset_field(None, 0)
        self.assertEqual(entry, "")
        self.assertIn("waiting", hint)
        self.assertIn("next Claude message", hint)  # says how a window opens
        self.assertNotIn("correction", hint)        # no phantom correction at offset 0

    def test_none_while_watching_explains_it_arms_on_next_window(self):
        # WATCHING with no active window (the reset passed with no usage since):
        # there is no fire time to show, so the hint must say what happens next
        # instead of the idle "waiting…" wording.
        entry, hint = format_reset_field(None, 0, watching=True)
        self.assertEqual(entry, "")
        self.assertIn("no active window", hint)
        self.assertIn("next reset", hint)

    def test_none_while_watching_quota_says_it_opens_a_window_itself(self):
        # quota mode does NOT wait for the user: with no active window the worker
        # fires immediately to open one (watch.py's quota idle-open), so the hint
        # must not claim it's waiting for the next Claude message.
        entry, hint = format_reset_field(None, 0, watching=True, quota=True)
        self.assertEqual(entry, "")
        self.assertIn("opening one", hint)
        self.assertNotIn("once you use Claude", hint)

    def test_none_while_idle_ignores_a_stale_quota_flag(self):
        # idle wording is mode-independent: quota only matters while watching (the
        # caller passes the LAST watch's mode, which is stale when stopped).
        _, hint = format_reset_field(None, 0, watching=False, quota=True)
        self.assertIn("waiting", hint)
        self.assertNotIn("opening one", hint)

    def test_none_with_correction_says_the_set_time_is_kept(self):
        # A manual correction must not silently disappear with the estimate — the
        # field blanking right after Start otherwise reads as "my time was lost".
        _, hint = format_reset_field(None, 42 * 60, watching=True)
        self.assertIn("+42", hint)
        self.assertIn("kept", hint)
        _, idle_hint = format_reset_field(None, -20 * 60, watching=False)
        self.assertIn("-20", idle_hint)
        self.assertIn("kept", idle_hint)

    def test_none_with_sub_minute_offset_reads_as_no_correction(self):
        # a stray sub-minute offset (e.g. a 20s CLI --reset-offset) is not a set time
        _, hint = format_reset_field(None, 20, watching=True)
        self.assertNotIn("kept", hint)

    def test_no_offset_is_auto_estimated_and_invites_override(self):
        entry, hint = format_reset_field(_local_raw(17, 0), 0)
        self.assertEqual(entry, "17:00")            # the fire time is shown in the field
        self.assertIn("auto-estimated", hint)       # flagged as a guess, not authoritative
        self.assertIn("set the real time", hint)    # invites a manual override

    def test_manual_offset_leads_with_the_locked_fire_time_not_the_estimate(self):
        entry, hint = format_reset_field(_local_raw(17, 0), 42 * 60)
        self.assertEqual(entry, "17:42")           # the locked-in fire time
        self.assertIn("17:42", hint)               # the hint reinforces the fire time
        self.assertIn("every reset", hint)         # reused, not one-shot
        self.assertNotIn("17:00", hint)            # the (often-wrong) raw estimate is NOT surfaced
        self.assertNotIn("correction", hint)       # not framed as an estimate + correction

    def test_negative_offset_still_shows_the_corrected_fire_time(self):
        entry, hint = format_reset_field(_local_raw(17, 30), -20 * 60)
        self.assertEqual(entry, "17:10")
        self.assertIn("17:10", hint)               # leads with the corrected time
        self.assertNotIn("17:30", hint)            # not the raw estimate

    def test_sub_minute_offset_reads_as_estimate_not_a_correction(self):
        # a nonzero correction that rounds to 0 minutes (e.g. a 20s CLI --reset-offset)
        # reads as the plain auto-estimate, not a manual fire time.
        entry, hint = format_reset_field(_local_raw(17, 0), 20)
        self.assertIn("auto-estimated", hint)
        self.assertNotIn("every reset", hint)

    def test_field_round_trips_through_offset_from_clock(self):
        # typing the displayed entry text back in yields the same offset (the
        # property the GUI relies on so a Return on an unchanged field is a no-op)
        raw = _local_raw(14, 0)
        entry, _ = format_reset_field(raw, 42 * 60)
        hh, mm = (int(p) for p in entry.split(":"))
        self.assertEqual(offset_from_clock(raw, hh, mm), 42 * 60)

    def test_idle_uses_future_tense_not_active_firing(self):
        # toggle OFF (idle): the hint must NOT claim it's actively firing — it's a
        # queued setting that only takes effect once started.
        _, hint = format_reset_field(_local_raw(17, 0), 42 * 60, watching=False)
        self.assertIn("will fire at 17:42", hint)
        self.assertNotIn("fires at 17:42", hint)   # no present-tense active claim while idle

    def test_watching_uses_present_tense_active_firing(self):
        # toggle ON (watching): it IS firing at the locked time, on every reset.
        _, hint = format_reset_field(_local_raw(17, 0), 42 * 60, watching=True)
        self.assertIn("fires at 17:42 every reset", hint)
        self.assertNotIn("will fire", hint)

    def test_watching_auto_estimate_also_reads_as_active(self):
        # even with no manual correction, while watching the time is locked and firing.
        _, hint = format_reset_field(_local_raw(17, 0), 0, watching=True)
        self.assertIn("fires at 17:00 every reset", hint)


    def test_watching_hint_says_how_long_until_it_fires(self):
        # the whole point: a bare "fires at 17:42" makes the reader subtract against
        # a reset hours away, which is the one thing they want to know.
        raw = _local_raw(17, 0)
        _, hint = format_reset_field(raw, 42 * 60, watching=True,
                                     now=raw - timedelta(hours=4, minutes=27))
        self.assertIn("fires at 17:42 every reset", hint)
        self.assertIn("in 5h 09m", hint)   # 4h27m to the ESTIMATE + the 42m correction

    def test_idle_hint_counts_down_to_the_queued_time(self):
        raw = _local_raw(17, 0)
        _, hint = format_reset_field(raw, 42 * 60, watching=False,
                                     now=raw - timedelta(minutes=18))
        self.assertIn("will fire at 17:42", hint)
        self.assertIn("in 1h 00m", hint)
        self.assertNotIn("fires at 17:42 every", hint)  # still no active-firing claim

    def test_auto_estimate_hint_counts_down_too(self):
        # the default first-run state — it also has a fire time, so it also says when.
        raw = _local_raw(17, 0)
        _, hint = format_reset_field(raw, 0, now=raw - timedelta(hours=2))
        self.assertIn("auto-estimated", hint)
        self.assertIn("in 2h 00m", hint)
        self.assertIn("set the real time", hint)   # the override invite survives

    def test_countdown_tracks_the_corrected_time_not_the_raw_estimate(self):
        # a NEGATIVE correction fires earlier than ccusage guessed; the countdown has
        # to shrink with it, or it contradicts the time shown right next to it.
        raw = _local_raw(17, 30)
        entry, hint = format_reset_field(raw, -20 * 60, watching=True,
                                         now=raw - timedelta(hours=1))
        self.assertEqual(entry, "17:10")
        self.assertIn("in 40m", hint)

    def test_passed_fire_time_reads_as_due_not_negative(self):
        raw = _local_raw(17, 0)
        _, hint = format_reset_field(raw, 0, watching=True, now=raw + timedelta(minutes=5))
        self.assertIn("due now", hint)
        self.assertNotIn("-", hint.split("·")[-1])

    def test_no_estimate_has_nothing_to_count_down_to(self):
        # no window, no fire time — a countdown there would be invented.
        _, hint = format_reset_field(None, 0, watching=True)
        self.assertNotIn("in ", hint.split("·")[-1])
        self.assertNotIn("due now", hint)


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
    def test_format_reset_field_round_trips_across_spring_forward(self):
        # the display must mirror offset_from_clock's re-localization: a correction to
        # 03:30 across the seam must RENDER as "03:30", not "02:30" from a naive
        # fixed-offset add (which would then overwrite the user's typed value).
        old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            raw = datetime(2026, 3, 8, 1, 30).astimezone().astimezone(timezone.utc)
            entry, _ = format_reset_field(raw, offset_from_clock(raw, 3, 30))
            self.assertEqual(entry, "03:30")  # not "02:30"
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            time.tzset()


class TestResetControlsState(unittest.TestCase):
    def test_idle_with_estimate_and_offset_enables_both(self):
        self.assertEqual(reset_controls_state(watching=False, has_estimate=True, offset=42 * 60),
                         (True, True))

    def test_watching_locks_everything(self):
        # settings apply at start, so the field + button are dead while watching
        self.assertEqual(reset_controls_state(watching=True, has_estimate=True, offset=42 * 60),
                         (False, False))

    def test_no_estimate_disables_the_field(self):
        # nothing to correct against yet -> field locked (button also dead at offset 0)
        self.assertEqual(reset_controls_state(watching=False, has_estimate=False, offset=0),
                         (False, False))

    def test_zero_offset_disables_only_the_use_estimate_button(self):
        # already on the estimate -> "use estimate" is a no-op, but the field stays open
        self.assertEqual(reset_controls_state(watching=False, has_estimate=True, offset=0),
                         (True, False))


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
        offset, error = reset_commit_state(_local_raw(17, 0), "17:42", 0)
        self.assertEqual(offset, 42 * 60)
        self.assertIsNone(error)

    def test_invalid_keeps_offset_and_reports_error(self):
        # a bad time keeps the current offset (doesn't wipe a good correction) and
        # surfaces the error message that blocks starting.
        offset, error = reset_commit_state(_local_raw(17, 0), "99:99", 1234)
        self.assertEqual(offset, 1234)
        self.assertIsNotNone(error)

    def test_empty_field_clears_error_and_keeps_offset(self):
        # the regression guard: clearing the field after a typo must NOT carry a stale
        # error (which would dead-end the Start button) — it's a clean no-op.
        offset, error = reset_commit_state(_local_raw(17, 0), "", 1234)
        self.assertEqual(offset, 1234)   # current offset preserved
        self.assertIsNone(error)         # error cleared -> Start is unblocked

    def test_no_estimate_is_a_clean_noop(self):
        offset, error = reset_commit_state(None, "17:42", 555)
        self.assertEqual(offset, 555)
        self.assertIsNone(error)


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
    def test_opens_at_the_baseline_when_the_content_is_smaller(self):
        self.assertEqual(opening_size((432, 500), (0, 0, 1920, 1040)), ((470, 600), (450, 590)))

    def test_opens_big_enough_for_the_content(self):
        self.assertEqual(opening_size((532, 783), (0, 0, 1920, 1040)), ((532, 783), (450, 590)))

    def test_stays_inside_a_work_area_shorter_than_the_baseline(self):
        # 1366x768 at 150% scaling: the minimum must give way along with the size.
        self.assertEqual(opening_size((532, 783), (0, 0, 910, 480)), ((532, 432), (450, 432)))

    def test_stays_inside_a_narrow_work_area(self):
        self.assertEqual(opening_size((532, 600), (0, 40, 416, 1040)), ((400, 600), (400, 590)))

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


if __name__ == "__main__":
    unittest.main()

