import os
import unittest
from datetime import timedelta
from unittest import mock

import _support  # noqa: F401
from _support import utc

from claude_continue import doctor, limits, osenv
from claude_continue.ccusage import CcusageUnavailable
from claude_continue.config import Config
from claude_continue.doctor import FAIL, OK, WARN
from claude_continue.model import Block


def _block(end):
    return Block(id="b", start=end - timedelta(hours=5), end=end, actual_end=None,
                 is_active=True, is_gap=False)


def _limited(reset_at):
    """A session parked on a limit that reset at ``reset_at`` — ready to resume."""
    return limits.LimitState(known=True, limited=True, kind="session", reset_at=reset_at)


class _ForcePlatform:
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


class TestCcusageCheck(unittest.TestCase):
    def test_active(self):
        c = doctor._check_ccusage(Config(), lambda t: _block(utc(2026, 1, 2, 13)), lambda: utc(2026, 1, 2, 12))
        self.assertEqual(c.status, OK)
        self.assertIn("resets", c.detail)

    def test_idle_warns(self):
        c = doctor._check_ccusage(Config(), lambda t: None, lambda: utc(2026, 1, 2, 12))
        self.assertEqual(c.status, WARN)

    def test_unavailable_fails(self):
        def boom(t):
            raise CcusageUnavailable("nope")
        self.assertEqual(doctor._check_ccusage(Config(), boom, lambda: utc(2026, 1, 2, 12)).status, FAIL)

    def test_skipped_when_fixed_schedule(self):
        def boom(t):
            raise CcusageUnavailable("nope")
        c = doctor._check_ccusage(Config(at="09:00"), boom, lambda: utc(2026, 1, 2, 12))
        self.assertEqual(c.status, OK)
        self.assertIn("not needed", c.detail)


class TestNodeCheck(unittest.TestCase):
    def test_missing_fails_in_auto_mode(self):
        self.assertEqual(doctor._check_node(Config(), which=lambda n: None).status, FAIL)

    def test_missing_warns_in_fixed_mode(self):
        self.assertEqual(doctor._check_node(Config(at="09:00"), which=lambda n: None).status, WARN)

    def test_macos_no_stable_dir(self):
        with _ForcePlatform("macos"), mock.patch("claude_continue.doctor.launchd_mod.stable_node_dir", return_value=None):
            c = doctor._check_node(Config(), which=lambda n: "/opt/node/bin/node" if n == "node" else None)
        self.assertEqual(c.status, OK)
        self.assertIn("/opt/node/bin", c.detail)

    def test_macos_with_stable_dir(self):
        with _ForcePlatform("macos"), mock.patch("claude_continue.doctor.launchd_mod.stable_node_dir", return_value="/opt/homebrew/bin"):
            c = doctor._check_node(Config(), which=lambda n: "/Users/x/.nvm/versions/node/v22/bin/node")
        self.assertEqual(c.status, OK)
        self.assertIn("stable node dir", c.detail)

    def test_macos_volatile_no_stable_warns(self):
        with _ForcePlatform("macos"), mock.patch("claude_continue.doctor.launchd_mod.stable_node_dir", return_value=None):
            c = doctor._check_node(Config(), which=lambda n: "/Users/x/.nvm/versions/node/v22/bin/node")
        self.assertEqual(c.status, WARN)
        self.assertIn("version-pinned", c.detail)

    def test_windows_just_reports_presence(self):
        with _ForcePlatform("windows"):
            c = doctor._check_node(Config(), which=lambda n: "C:\\node\\node.exe")
        self.assertEqual(c.status, OK)
        self.assertNotIn("launchd", c.detail)


class TestAgentCheck(unittest.TestCase):
    def test_running(self):
        self.assertEqual(doctor._check_agent(lambda: ("running", "up")).status, OK)

    def test_absent(self):
        self.assertEqual(doctor._check_agent(lambda: ("absent", "no")).status, WARN)

    def test_installed_not_running(self):
        self.assertEqual(doctor._check_agent(lambda: ("installed", "idle")).status, WARN)


class TestConfigCheck(unittest.TestCase):
    def test_invalid_at_fails(self):
        self.assertEqual(doctor._check_config(Config(at="99:99")).status, FAIL)

    def test_summary_every(self):
        c = doctor._check_config(Config(every_hours=5, anchor="06:00"))
        self.assertEqual(c.status, OK)
        self.assertIn("every 5h", c.detail)

    def test_summary_keystroke(self):
        c = doctor._check_config(Config(keystroke=True, window_title="WT"))
        self.assertIn("keystroke", c.detail)

    def test_summary_keystroke_all_on_windows(self):
        with mock.patch.object(doctor.osenv, "detect", return_value=osenv.WINDOWS):
            c = doctor._check_config(Config(keystroke_all=True))
        self.assertIn("continue all", c.detail)

    def test_summary_keystroke_all_off_windows_falls_through(self):
        # keystroke_all only fires on Windows; elsewhere it must not claim "continue all"
        with mock.patch.object(doctor.osenv, "detect", return_value=osenv.MACOS):
            c = doctor._check_config(Config(keystroke_all=True))
        self.assertNotIn("continue all", c.detail)

    def test_summary_quota_mode(self):
        c = doctor._check_config(Config(start_window=True))
        self.assertEqual(c.status, OK)
        self.assertIn("quota", c.detail)

    def test_nonpositive_timing_warns(self):
        c = doctor._check_config(Config(poll_interval=0))
        self.assertEqual(c.status, WARN)
        self.assertIn("poll_interval", c.detail)

    def test_poll_interval_ignored_in_fixed_schedule(self):
        # poll/verify/timeout aren't used by a fixed schedule, so don't warn.
        c = doctor._check_config(Config(poll_interval=0, every_hours=5))
        self.assertEqual(c.status, OK)

    def test_retry_interval_still_warns_in_fixed_schedule(self):
        # retry_interval DOES drive the failed-fire backoff even in fixed mode.
        c = doctor._check_config(Config(retry_interval=0, every_hours=5))
        self.assertEqual(c.status, WARN)
        self.assertIn("retry_interval", c.detail)


class TestLimitGateCheck(unittest.TestCase):
    """With the gate on, an unreadable transcript silently resumes nothing. That
    quiet is deliberate (better silent than typing into working terminals), which
    makes the doctor the only place it can be surfaced."""

    NOW = utc(2026, 1, 2, 12)

    def _check(self, cfg, states):
        return doctor._check_limit_gate(cfg, lambda: self.NOW, states=lambda c, n: states)

    def test_ready_session_reports_ok(self):
        c = self._check(Config(), [("app", _limited(self.NOW - timedelta(minutes=1)))])
        self.assertEqual(c.status, OK)
        self.assertIn("ready", c.detail)

    def test_unreadable_transcript_warns_loudly(self):
        c = self._check(Config(), [("app", limits.UNKNOWN)])
        self.assertEqual(c.status, WARN)
        self.assertIn("no readable transcript", c.detail)

    def test_a_model_capped_session_is_not_reported_as_all_good(self):
        # The gate is working exactly as designed here — but that session is stopped
        # and no reset of ours frees it, so an OK would send the user away from the
        # one session that needs them by hand.
        cap = limits.LimitState(known=True, limited=True, kind="model",
                                reset_at=self.NOW + timedelta(hours=2))
        c = self._check(Config(), [("app", cap)])
        self.assertEqual(c.status, WARN)
        self.assertIn("app", c.detail)
        self.assertIn("model limit", c.detail)

    def test_an_aged_out_cap_does_not_keep_warning_forever(self):
        # abandoned, not waiting on anyone: summarise already calls it stale, and a
        # standing warning for a session nobody is coming back to is just noise.
        old = limits.LimitState(known=True, limited=True, kind="model",
                                reset_at=self.NOW - limits.RESUME_WINDOW - timedelta(hours=1))
        self.assertEqual(self._check(Config(), [("app", old)]).status, OK)

    def test_no_sessions_warns(self):
        self.assertEqual(self._check(Config(), []).status, WARN)

    def test_gate_off_warns_that_everything_gets_typed_into(self):
        c = self._check(Config(require_limit=False), [])
        self.assertEqual(c.status, WARN)
        self.assertIn("gate OFF", c.detail)

    def test_not_applicable_to_actions_that_type_into_nothing(self):
        for cfg in (Config(exec_cmd="claude -p go"), Config(start_window=True)):
            c = self._check(cfg, [])
            self.assertEqual(c.status, OK)
            self.assertIn("not used", c.detail)

    def test_probe_failure_is_reported_not_raised(self):
        def boom(cfg, now):
            raise RuntimeError("wmi exploded")

        c = doctor._check_limit_gate(Config(), lambda: self.NOW, states=boom)
        self.assertEqual(c.status, FAIL)
        self.assertIn("wmi exploded", c.detail)


class TestActionCheck(unittest.TestCase):
    def _check(self, cfg, **kw):
        kw.setdefault("which", lambda n: "/bin/" + n)
        kw.setdefault("exists", lambda p: True)
        kw.setdefault("preview", lambda: ["s"])
        return doctor._check_action(cfg, **kw)

    def test_exec_found(self):
        c = self._check(Config(exec_cmd="claude -p go"))
        self.assertEqual(c.status, OK)
        self.assertIn("headless", c.detail)

    def test_exec_binary_missing_warns(self):
        c = self._check(Config(exec_cmd="nope -p go"), which=lambda n: None)
        self.assertEqual(c.status, WARN)
        self.assertIn("not found on PATH", c.detail)

    def test_exec_empty_fails(self):
        self.assertEqual(self._check(Config(exec_cmd="   ")).status, FAIL)

    def test_exec_unparseable_fails(self):
        self.assertEqual(self._check(Config(exec_cmd='a "b')).status, FAIL)

    def test_macos_iterm_missing_fails(self):
        with _ForcePlatform("macos"):
            c = self._check(Config(), exists=lambda p: False)
        self.assertEqual(c.status, FAIL)
        self.assertIn("iTerm2", c.detail)

    def test_macos_sessions_ok(self):
        with _ForcePlatform("macos"):
            c = self._check(Config(), exists=lambda p: True, preview=lambda: ["sess A"])
        self.assertEqual(c.status, OK)

    def test_macos_no_sessions_warns(self):
        with _ForcePlatform("macos"):
            c = self._check(Config(), exists=lambda p: True, preview=lambda: [])
        self.assertEqual(c.status, WARN)

    def test_macos_preview_actionerror_warns(self):
        from claude_continue.action import ActionError
        with _ForcePlatform("macos"):
            c = self._check(Config(), exists=lambda p: True, preview=lambda: (_ for _ in ()).throw(ActionError("boom")))
        self.assertEqual(c.status, WARN)
        self.assertIn("boom", c.detail)

    def test_windows_no_config_warns(self):
        with _ForcePlatform("windows"):
            c = self._check(Config())
        self.assertEqual(c.status, WARN)
        self.assertIn("no resume action", c.detail)

    def test_tmux_keystroke_all_empty_preview_no_nameerror(self):
        # regression: tmux + keystroke_all reaching the empty-preview branch referenced
        # `plat`, which was only assigned on the non-tmux path -> NameError crashed doctor.
        with _ForcePlatform("windows"):
            c = self._check(Config(tmux=True, keystroke_all=True), preview=lambda: [])
        self.assertEqual(c.status, WARN)  # must return cleanly, not raise NameError

    def test_windows_keystroke_no_powershell_fails(self):
        with _ForcePlatform("windows"):
            c = self._check(Config(keystroke=True), which=lambda n: None)
        self.assertEqual(c.status, FAIL)
        self.assertIn("PowerShell", c.detail)

    def test_windows_keystroke_ok(self):
        with _ForcePlatform("windows"):
            c = self._check(Config(keystroke=True), which=lambda n: "powershell.exe",
                            preview=lambda: ["keystroke 'continue' -> window 'Windows Terminal'"])
        self.assertEqual(c.status, OK)

    def test_windows_keystroke_target_window_missing_fails(self):
        # the honest probe: no open window matches the target -> SendKeys has
        # nothing to type into, so report FAIL (and list what IS open) rather than
        # a misleading dry-run OK.
        with _ForcePlatform("windows"):
            c = self._check(Config(keystroke=True, window_title="Windows Terminal"),
                            which=lambda n: "powershell.exe",
                            window_titles=lambda: ["⠂ some tab title", "Chrome"])
        self.assertEqual(c.status, FAIL)
        self.assertIn("window-title", c.detail)
        self.assertIn("Windows Terminal", c.detail)
        self.assertIn("some tab title", c.detail)  # lists the open windows

    def test_windows_keystroke_no_windows_open_fails(self):
        # empty window list -> still FAIL, with the "(none open)" formatting branch
        with _ForcePlatform("windows"):
            c = self._check(Config(keystroke=True, window_title="WT"),
                            which=lambda n: "powershell.exe",
                            window_titles=lambda: [])
        self.assertEqual(c.status, FAIL)
        self.assertIn("(none open)", c.detail)

    def test_windows_keystroke_empty_title_fails(self):
        with _ForcePlatform("windows"):
            c = self._check(Config(keystroke=True, window_title=""),
                            which=lambda n: "powershell.exe",
                            window_titles=lambda: ["Notepad"], preview=lambda: ["keystroke"])
        self.assertEqual(c.status, FAIL)
        self.assertIn("empty", c.detail)

    def test_windows_keystroke_two_matching_windows_fails(self):
        # SendKeys types only when exactly one window matches; the doctor said OK and
        # every fire then failed with "2 windows match; typed nothing".
        with _ForcePlatform("windows"):
            c = self._check(Config(keystroke=True, window_title="Windows Terminal"),
                            which=lambda n: "powershell.exe",
                            window_titles=lambda: ["a - Windows Terminal", "b - Windows Terminal"],
                            preview=lambda: ["keystroke"])
        self.assertEqual(c.status, FAIL)
        self.assertIn("2 open windows", c.detail)

    def test_windows_keystroke_target_window_present_ok(self):
        with _ForcePlatform("windows"):
            c = self._check(Config(keystroke=True, window_title="My Term"),
                            which=lambda n: "powershell.exe",
                            window_titles=lambda: ["My Term - claude"],
                            preview=lambda: ["keystroke 'continue' -> window 'My Term'"])
        self.assertEqual(c.status, OK)

    def test_windows_keystroke_all_no_powershell_fails(self):
        with _ForcePlatform("windows"):
            c = self._check(Config(keystroke_all=True), which=lambda n: None)
        self.assertEqual(c.status, FAIL)
        self.assertIn("PowerShell", c.detail)

    def test_windows_keystroke_all_lists_sessions_ok(self):
        with _ForcePlatform("windows"):
            c = self._check(Config(keystroke_all=True), which=lambda n: "powershell.exe",
                            preview=lambda: ["continue -> claude (pid 22108)", "continue -> claude (pid 35552)"])
        self.assertEqual(c.status, OK)
        self.assertIn("pid 22108", c.detail)

    def test_windows_keystroke_all_no_sessions_warns(self):
        # nothing running to continue right now -> WARN, not a hard FAIL, and the
        # message must NOT cite filter/skip_busy (continue-all ignores them, #8).
        with _ForcePlatform("windows"):
            c = self._check(Config(keystroke_all=True, require_limit=False),
                            which=lambda n: "powershell.exe", preview=lambda: [])
        self.assertEqual(c.status, WARN)
        self.assertIn("no running Claude sessions", c.detail)

    def test_gated_empty_preview_does_not_claim_the_processes_are_missing(self):
        # With the gate on, an empty preview usually means sessions ARE running and
        # simply aren't limited. "no running Claude sessions" would send the user
        # hunting for a process problem that doesn't exist.
        with _ForcePlatform("windows"):
            c = self._check(Config(keystroke_all=True), which=lambda n: "powershell.exe",
                            preview=lambda: [])
        self.assertEqual(c.status, WARN)
        self.assertNotIn("no running Claude sessions", c.detail)
        self.assertIn("limits check", c.detail)
        self.assertNotIn("filter", c.detail)
        self.assertNotIn("skip_busy", c.detail)

    def test_windows_keystroke_probe_failure_does_not_block(self):
        # if we can't enumerate windows, don't FAIL on a guess — fall through.
        def boom():
            raise RuntimeError("powershell down")
        with _ForcePlatform("windows"):
            c = self._check(Config(keystroke=True, window_title="WT"),
                            which=lambda n: "powershell.exe",
                            window_titles=boom,
                            preview=lambda: ["keystroke 'continue' -> window 'WT'"])
        self.assertEqual(c.status, OK)


class TestRunChecks(unittest.TestCase):
    def test_all_ok_on_macos(self):
        with _ForcePlatform("macos"):
            checks = doctor.run_checks(
                Config(),
                which=lambda n: "/opt/node/bin/node",
                iterm_exists=lambda p: True,
                ccusage_probe=lambda t: _block(utc(2026, 1, 2, 13)),
                scheduler_describe=lambda: ("running", "up"),
                action_preview=lambda: ["s"],
                session_states=lambda cfg, now: [("app", _limited(utc(2026, 1, 2, 11)))],
                now=lambda: utc(2026, 1, 2, 12),
            )
        self.assertEqual(doctor.worst_status(checks), OK)
        self.assertEqual({c.name for c in checks},
                         {"python", "platform", "ccusage", "node", "agent", "config",
                          "action", "limits"})

    def test_threads_window_titles_into_keystroke_check(self):
        with _ForcePlatform("windows"):
            checks = doctor.run_checks(
                Config(keystroke=True, window_title="Nope"),
                which=lambda n: "C:\\bin\\%s.exe" % n,  # node + powershell present
                ccusage_probe=lambda t: _block(utc(2026, 1, 2, 13)),
                scheduler_describe=lambda: ("running", "up"),
                action_preview=lambda: ["x"],
                window_titles=lambda: ["Other Window"],  # nothing starts with "Nope"
                # injected: the default reads the developer's real ~/.claude transcripts
                session_states=lambda cfg, now: [],
                now=lambda: utc(2026, 1, 2, 12),
            )
        action = next(c for c in checks if c.name == "action")
        self.assertEqual(action.status, FAIL)

    def test_worst_status_precedence(self):
        Check = doctor.Check
        self.assertEqual(doctor.worst_status([Check("a", OK, ""), Check("b", WARN, ""), Check("c", FAIL, "")]), FAIL)
        self.assertEqual(doctor.worst_status([Check("a", OK, ""), Check("b", WARN, "")]), WARN)
        self.assertEqual(doctor.worst_status([Check("a", OK, "")]), OK)


class TestDoctorCommand(unittest.TestCase):
    def _run(self, checks):
        import io
        from contextlib import redirect_stdout
        from claude_continue import cli
        args = cli.build_parser().parse_args(["doctor"])
        with mock.patch("claude_continue.cli.doctor.run_checks", return_value=checks):
            with redirect_stdout(io.StringIO()):
                return cli.cmd_doctor(args)

    def test_exit_1_on_fail(self):
        self.assertEqual(self._run([doctor.Check("x", FAIL, "bad")]), 1)

    def test_exit_0_on_warn(self):
        self.assertEqual(self._run([doctor.Check("x", WARN, "meh")]), 0)

    def test_exit_0_on_all_ok(self):
        self.assertEqual(self._run([doctor.Check("x", OK, "good")]), 0)


if __name__ == "__main__":
    unittest.main()
