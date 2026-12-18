import io
import sys
import unittest
from unittest import mock

import _support  # noqa: F401

from claude_continue import action, cli, doctor


class _Cp1252Stream:
    """A stdout-like stream on a legacy code page: writing a glyph it can't encode
    raises UnicodeEncodeError, exactly like a real Windows cp1252 console (the
    crash the doctor hit on ✓)."""

    encoding = "cp1252"

    def __init__(self):
        self.text = ""

    def write(self, s):
        s.encode("cp1252")  # raises on ✓ / ✳ — mirrors the console
        self.text += s
        return len(s)

    def flush(self):
        pass

# Commands under test print() and argparse writes usage to stderr; capture both so
# a passing run is silent (and can't be mistaken for failure output). The test
# runner grabbed the real streams before this ran, so failures still surface.
_streams = {}


def setUpModule():
    _streams["out"], _streams["err"] = sys.stdout, sys.stderr
    sys.stdout = io.StringIO()
    sys.stderr = io.StringIO()


def tearDownModule():
    sys.stdout, sys.stderr = _streams["out"], _streams["err"]


def _non_none(d):
    return {k: v for k, v in d.items() if v is not None}


class TestForceUtf8Stdio(unittest.TestCase):
    def test_noop_off_windows(self):
        with mock.patch.object(cli.os, "name", "posix"):
            cli._force_utf8_stdio()  # early return, never raises

    def test_windows_swallows_streams_without_reconfigure(self):
        # best-effort: a stream lacking reconfigure() (e.g. a captured StringIO)
        # must be tolerated, not crash the CLI.
        with mock.patch.object(cli.os, "name", "nt"), \
             mock.patch.object(cli.sys, "stdout", object()), \
             mock.patch.object(cli.sys, "stderr", object()):
            cli._force_utf8_stdio()  # AttributeError swallowed

    def test_windows_reconfigures_to_utf8(self):
        calls = []

        class FakeStream:
            def reconfigure(self, **kw):
                calls.append(kw)

        with mock.patch.object(cli.os, "name", "nt"), \
             mock.patch.object(cli.sys, "stdout", FakeStream()), \
             mock.patch.object(cli.sys, "stderr", FakeStream()):
            cli._force_utf8_stdio()
        self.assertTrue(all(c.get("encoding") == "utf-8" for c in calls))
        self.assertEqual(len(calls), 2)  # stdout + stderr

    def test_windows_rebuilds_stream_without_reconfigure(self):
        # the frozen windowed exe's stream has no reconfigure() but does expose a
        # raw .buffer — rebuild a UTF-8 TextIOWrapper over it (the in-place
        # reconfigure alone wasn't enough, which is why the shipped doctor still
        # crashed). After this, the glyphs encode instead of raising.
        class NoReconfigure:
            encoding = "cp1252"

            def __init__(self, buffer):
                self.buffer = buffer

        stream = NoReconfigure(io.BytesIO())
        with mock.patch.object(cli.os, "name", "nt"), \
             mock.patch.object(cli.sys, "stdout", stream), \
             mock.patch.object(cli.sys, "stderr", stream):
            cli._force_utf8_stdio()
            self.assertEqual(cli.sys.stdout.encoding, "utf-8")
            self.assertEqual(cli.sys.stderr.encoding, "utf-8")


class TestDoctorOutputOnLegacyConsole(unittest.TestCase):
    """The reported crash: `doctor` printed ✓ to a cp1252 console and tracebacked."""

    def test_emit_survives_unencodable_glyph(self):
        stream = _Cp1252Stream()
        with mock.patch.object(cli.sys, "stdout", stream):
            cli._emit("✓ all good")  # must not raise
        self.assertIn("all good", stream.text)

    def test_symbols_fall_back_to_ascii_on_legacy_codepage(self):
        with mock.patch.object(cli.sys, "stdout", _Cp1252Stream()):
            syms = cli._doctor_symbols()
        self.assertEqual(syms[doctor.OK], "[ok]")
        self.assertEqual(syms[doctor.WARN], "[!]")
        self.assertEqual(syms[doctor.FAIL], "[X]")

    def test_symbols_use_glyphs_when_encodable(self):
        class Utf8Stream:
            encoding = "utf-8"

        with mock.patch.object(cli.sys, "stdout", Utf8Stream()):
            syms = cli._doctor_symbols()
        self.assertEqual(syms[doctor.OK], "✓")
        self.assertEqual(syms[doctor.WARN], "!")
        self.assertEqual(syms[doctor.FAIL], "✗")

    def test_cmd_doctor_does_not_crash_on_cp1252(self):
        # detail carries the ✳ from the default filter — the other glyph that
        # crashed alongside the ✓ status symbol.
        checks = [doctor.Check("config", doctor.OK, "filter ['claude', '✳']")]
        stream = _Cp1252Stream()
        args = cli.build_parser().parse_args(["doctor"])
        with mock.patch("claude_continue.cli.doctor.run_checks", return_value=checks), \
             mock.patch.object(cli.sys, "stdout", stream):
            rc = cli.cmd_doctor(args)
        self.assertEqual(rc, 0)
        self.assertIn("config", stream.text)  # it printed, instead of raising
        # and the ASCII status symbol was actually selected (not just _emit's
        # replace-backstop masking the ✓) — proves the fallback is wired into the
        # command, not only the _doctor_symbols() unit.
        self.assertIn("[ok]", stream.text)


class TestGuiCommand(unittest.TestCase):
    def test_clears_stale_update_before_launching_gui(self):
        # cmd_gui is the only caller of cleanup_stale_update — it must run it (to
        # reap a leftover <exe>.old from a prior self-update) BEFORE opening the GUI.
        from claude_continue import gui, update
        order = []
        with mock.patch.object(update, "cleanup_stale_update", side_effect=lambda: order.append("cleanup")), \
             mock.patch.object(gui, "run", side_effect=lambda **kw: order.append("run")):
            cli.cmd_gui(cli.build_parser().parse_args(["gui"]))
        self.assertEqual(order, ["cleanup", "run"])

    def test_stale_warning_is_passed_into_the_gui(self):
        # The warning only arises on the frozen windowed Windows build (no console),
        # so it must reach the Tk GUI, not stdout (where it would silently vanish).
        from claude_continue import gui, update
        seen = {}
        with mock.patch.object(update, "cleanup_stale_update",
                               return_value="the last update to v9.9.9 didn't complete — try Update again"), \
             mock.patch.object(gui, "run", side_effect=lambda **kw: seen.update(kw)):
            cli.cmd_gui(cli.build_parser().parse_args(["gui"]))
        self.assertIn("v9.9.9", seen.get("stale_warning", ""))


class TestUninstallApp(unittest.TestCase):
    def test_app_flag_routes_to_complete_removal(self):
        from claude_continue import selfremove
        args = cli.build_parser().parse_args(["uninstall", "--app"])
        summary = {"agent_removed": True, "deleted": [], "bundle": "/Applications/x.app",
                   "bundle_scheduled": True, "frozen": True}
        with mock.patch.object(selfremove, "remove", return_value=summary) as rm:
            rc = cli.cmd_uninstall(args)
        self.assertEqual(rc, 0)
        rm.assert_called_once()
        self.assertTrue(rm.call_args.kwargs.get("purge_config"))

    def test_a_failed_agent_removal_is_not_called_none_installed(self):
        # scheduler.uninstall raising left agent_removed False, and the CLI said
        # "no unattended agent was installed" under the logged failure.
        from claude_continue import selfremove
        args = cli.build_parser().parse_args(["uninstall", "--app"])
        with mock.patch.object(selfremove.scheduler, "uninstall",
                               side_effect=OSError("access denied")), \
             mock.patch.object(selfremove, "leftover_paths", return_value=[]), \
             mock.patch.object(selfremove, "leftover_files", return_value=[]), \
             mock.patch("claude_continue.winshortcut.unregister"), \
             mock.patch.object(selfremove, "removal_target", return_value=None), \
             mock.patch("builtins.print") as out:
            cli.cmd_uninstall(args)
        printed = [str(c.args[0]) for c in out.call_args_list]
        self.assertIn("agent removal failed: access denied", printed)
        self.assertNotIn("no unattended agent was installed", printed)

    def test_a_kept_app_is_said_to_be_kept(self):
        # DECISION U28
        from claude_continue import selfremove
        args = cli.build_parser().parse_args(["uninstall", "--app"])
        summary = {"agent_removed": False, "agent_failed": True, "deleted": [],
                   "bundle": r"C:\app", "bundle_scheduled": False, "frozen": True,
                   "kept": True}
        with mock.patch.object(selfremove, "remove", return_value=summary), \
             mock.patch("builtins.print") as out:
            cli.cmd_uninstall(args)
        printed = " ".join(str(c.args[0]) for c in out.call_args_list)
        self.assertIn("kept the app", printed)
        self.assertNotIn("manually", printed)
        # no app to schedule, under an agent not shown removed: still not "manually"
        summary = dict(summary, kept=False, bundle=None)
        with mock.patch.object(selfremove, "remove", return_value=summary), \
             mock.patch("builtins.print") as out:
            cli.cmd_uninstall(args)
        self.assertNotIn("manually", " ".join(str(c.args[0]) for c in out.call_args_list))
        # from source: not "remove the repo" either
        summary = dict(summary, frozen=False)
        with mock.patch.object(selfremove, "remove", return_value=summary), \
             mock.patch("builtins.print") as out:
            cli.cmd_uninstall(args)
        self.assertNotIn("remove the repo", " ".join(str(c.args[0]) for c in out.call_args_list))

    def test_a_partial_removal_exits_1(self):
        from claude_continue import selfremove
        args = cli.build_parser().parse_args(["uninstall", "--app"])
        base = {"agent_removed": True, "deleted": [], "bundle": r"C:\app",
                "bundle_scheduled": True, "frozen": True}
        for change, rc in (({}, 0), ({"agent_failed": True}, 1),
                           ({"bundle_scheduled": False}, 1)):
            with mock.patch.object(selfremove, "remove", return_value=dict(base, **change)), \
                 mock.patch("builtins.print"):
                self.assertEqual(cli.cmd_uninstall(args), rc, change)

    def test_a_step_that_failed_exits_1_from_source_too(self):
        from claude_continue import selfremove

        def remove(purge_config, logger):
            logger("couldn't delete %s: %s", "/cfg", "denied")
            return {"agent_removed": True, "deleted": [], "bundle": None,
                    "bundle_scheduled": False, "frozen": False}

        args = cli.build_parser().parse_args(["uninstall", "--app"])
        with mock.patch.object(selfremove, "remove", side_effect=remove), \
             mock.patch("builtins.print"):
            self.assertEqual(cli.cmd_uninstall(args), 1)

    def test_a_failed_plain_uninstall_says_so(self):
        from claude_continue import scheduler
        args = cli.build_parser().parse_args(["uninstall"])
        with mock.patch.object(scheduler, "uninstall", side_effect=RuntimeError("denied")), \
             mock.patch("builtins.print") as out:
            self.assertEqual(cli.cmd_uninstall(args), 1)
        self.assertIn("couldn't uninstall the unattended agent: denied",
                      str(out.call_args[0][0]))

    def test_plain_uninstall_does_not_self_remove(self):
        from claude_continue import scheduler, selfremove
        args = cli.build_parser().parse_args(["uninstall"])
        with mock.patch.object(scheduler, "uninstall", return_value=True), \
             mock.patch.object(selfremove, "remove") as rm:
            rc = cli.cmd_uninstall(args)
        self.assertEqual(rc, 0)
        rm.assert_not_called()


class TestStatusQuotaMode(unittest.TestCase):
    def test_status_shows_open_window_not_send_continue(self):
        import contextlib
        import io
        from claude_continue.ccusage import CcusageUnavailable
        args = cli.build_parser().parse_args(["status", "--start-window"])
        buf = io.StringIO()
        with mock.patch("claude_continue.cli.get_active_block", side_effect=CcusageUnavailable("x")), \
             contextlib.redirect_stdout(buf):
            cli.cmd_status(args)
        out = buf.getvalue()
        self.assertIn("open window (quota)", out)
        self.assertNotIn("send", out)  # not the resume/broadcast wording


class TestStatusLimitGate(unittest.TestCase):
    """`status` is the line that says what the gate WOULD touch, so it has to be as
    honest as the GUI panel about a session nothing will touch."""

    def _gate(self, states):
        import contextlib
        import io as _io
        from datetime import datetime, timezone
        from claude_continue.config import Config
        now = datetime(2026, 8, 5, 6, tzinfo=timezone.utc)
        buf = _io.StringIO()
        with mock.patch("claude_continue.cli.action.session_states",
                        return_value=states), \
             mock.patch("claude_continue.cli._utc_now", return_value=now), \
             contextlib.redirect_stdout(buf):
            cli._print_limit_gate(Config(require_limit=True))
        return buf.getvalue()

    def test_a_model_cap_is_not_reported_as_waiting_for_its_reset(self):
        # `waiting()` is kind-blind, so a model cap with a reset ahead used to print
        # "waiting (until 19:00)" — a queue position for a session `continue` cannot
        # move, then or ever.
        from datetime import datetime, timedelta, timezone
        from claude_continue import limits
        now = datetime(2026, 8, 5, 6, tzinfo=timezone.utc)
        out = self._gate([("HRManager", limits.LimitState(
            known=True, limited=True, kind="model", reset_at=now + timedelta(hours=2)))])
        self.assertIn("held", out)
        self.assertIn("model limit", out)
        self.assertNotIn("waiting (until", out)

    def test_an_unreadable_transcript_is_not_claimed_as_a_model_cap(self):
        # The branch tests state.capped (known AND limited AND kind), not a bare kind
        # check: a state we could not read carries no claim at all, and must reach the
        # "unknown" arm rather than a definite statement about a limit.
        from datetime import datetime, timezone
        from claude_continue import limits
        now = datetime(2026, 8, 5, 6, tzinfo=timezone.utc)
        out = self._gate([("HRManager", limits.LimitState(
            known=False, limited=True, kind="model", reset_at=now))])
        self.assertIn("unknown", out)
        self.assertNotIn("model limit", out)

    def test_a_session_cap_still_reports_its_reset(self):
        # the branch above must not swallow the kind the gate really does act on.
        from datetime import datetime, timedelta, timezone
        from claude_continue import limits
        now = datetime(2026, 8, 5, 6, tzinfo=timezone.utc)
        out = self._gate([("HRManager", limits.LimitState(
            known=True, limited=True, kind="session", reset_at=now + timedelta(hours=2)))])
        self.assertIn("waiting (until", out)


class TestUpdateCommand(unittest.TestCase):
    def _run(self, info, apply=False):
        from claude_continue import update
        args = cli.build_parser().parse_args(["update"] + (["--apply"] if apply else []))
        with mock.patch.object(update, "check", return_value=info):
            return cli.cmd_update(args)

    def test_up_to_date_returns_zero(self):
        from claude_continue.update import UpdateInfo
        self.assertEqual(self._run(UpdateInfo("0.5.1", "v0.5.1", False, None, None)), 0)

    def test_error_returns_one(self):
        from claude_continue.update import UpdateInfo
        self.assertEqual(self._run(UpdateInfo("0.5.1", None, False, None, None, error="net")), 1)

    def test_newer_from_source_reports_without_applying(self):
        from claude_continue import update
        from claude_continue.update import UpdateInfo
        info = UpdateInfo("0.5.1", "v0.6.0", True, "a.zip", "https://x")
        args = cli.build_parser().parse_args(["update", "--apply"])
        with mock.patch.object(update, "check", return_value=info), \
             mock.patch.object(update, "is_frozen", return_value=False), \
             mock.patch.object(update, "apply_update") as ap:
            rc = cli.cmd_update(args)
        self.assertEqual(rc, 0)
        ap.assert_not_called()  # from source -> never auto-applies

    def test_newer_frozen_with_apply_calls_apply_update(self):
        from claude_continue import update
        from claude_continue.update import UpdateInfo
        info = UpdateInfo("0.5.1", "v0.6.0", True, "a.zip", "https://x")
        args = cli.build_parser().parse_args(["update", "--apply"])
        with mock.patch.object(update, "check", return_value=info), \
             mock.patch.object(update, "is_frozen", return_value=True), \
             mock.patch.object(update, "apply_update", return_value="/Applications/x.app") as ap:
            rc = cli.cmd_update(args)
        self.assertEqual(rc, 0)
        ap.assert_called_once()


    def test_a_temp_folder_update_cant_use_is_said_before_downloading(self):
        from claude_continue import update
        from claude_continue.update import UpdateInfo
        info = UpdateInfo("0.5.1", "v0.6.0", True, "a.zip", "https://x")
        args = cli.build_parser().parse_args(["update", "--apply"])
        with mock.patch.object(update, "check", return_value=info), \
             mock.patch.object(update, "is_frozen", return_value=True), \
             mock.patch.object(update.osenv, "detect", return_value="windows"), \
             mock.patch.object(update.tempfile, "gettempdir", return_value=r"C:\A&B\Temp"), \
             mock.patch.object(update, "apply_update") as ap, \
             mock.patch("builtins.print") as out:
            rc = cli.cmd_update(args)
        self.assertEqual(rc, 1)
        ap.assert_not_called()
        printed = " ".join(str(c.args[0]) for c in out.call_args_list)
        self.assertNotIn("downloading", printed)
        self.assertIn("temp folder", printed)


class TestParser(unittest.TestCase):
    def test_each_subcommand_parses(self):
        p = cli.build_parser()
        for cmd in ["status", "watch", "once", "fire", "install", "uninstall"]:
            args = p.parse_args([cmd])
            self.assertTrue(hasattr(args, "func"))

    def test_no_subcommand_errors(self):
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args([])

    def test_keystroke_all_help_describes_console_injection_not_tabs(self):
        # the mechanism is console-input injection, NOT tab cycling — the help must
        # not promise a focus-stealing tab walk that never happens.
        import argparse
        p = cli.build_parser()
        sub = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
        help_text = sub.choices["watch"].format_help()
        self.assertIn("console input", help_text)
        self.assertNotIn("cycles a terminal", help_text)


class TestOverridesRoundTrip(unittest.TestCase):
    def test_every_refuses_an_interval_under_a_minute(self):
        with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["watch", "--every", "0.001"])

    def test_install_flags_reconstruct_to_watch(self):
        p = cli.build_parser()
        install_args = p.parse_args([
            "install",
            "--exec", "claude -p 'go' --permission-mode bypassPermissions",
            "--buffer", "120",
            "--no-skip-busy",
            "--filter", "claude,✳",
            "--all",
            "--every", "5",
            "--anchor", "06:00",
        ])
        argv = cli.overrides_to_argv(cli.build_overrides(install_args))

        # re-parse the reconstructed flags under `watch`
        watch_args = p.parse_args(["watch"] + argv)
        before = _non_none(cli.build_overrides(install_args))
        after = _non_none(cli.build_overrides(watch_args))
        self.assertEqual(before, after)

    def test_skip_busy_true_emits_flag(self):
        argv = cli.overrides_to_argv({"skip_busy": True})
        self.assertEqual(argv, ["--skip-busy"])

    def test_skip_busy_false_emits_negation(self):
        argv = cli.overrides_to_argv({"skip_busy": False})
        self.assertEqual(argv, ["--no-skip-busy"])

    def test_none_values_skipped(self):
        self.assertEqual(cli.overrides_to_argv({"buffer": None, "text": None}), [])

    def test_keystroke_flags_roundtrip(self):
        p = cli.build_parser()
        install_args = p.parse_args(["install", "--keystroke", "--window-title", "My Term"])
        argv = cli.overrides_to_argv(cli.build_overrides(install_args))
        self.assertIn("--keystroke", argv)
        self.assertIn("--window-title", argv)
        watch_args = p.parse_args(["watch"] + argv)
        self.assertTrue(watch_args.keystroke)
        self.assertEqual(watch_args.window_title, "My Term")

    def test_keystroke_all_flag_roundtrips(self):
        p = cli.build_parser()
        install_args = p.parse_args(["install", "--keystroke-all"])
        argv = cli.overrides_to_argv(cli.build_overrides(install_args))
        self.assertIn("--keystroke-all", argv)
        watch_args = p.parse_args(["watch"] + argv)
        self.assertTrue(watch_args.keystroke_all)

    def test_keystroke_all_true_emits_bare_flag(self):
        self.assertEqual(cli.overrides_to_argv({"keystroke_all": True}), ["--keystroke-all"])

    def test_launchd_only_fields_not_emitted(self):
        self.assertEqual(cli.overrides_to_argv({"node_path": "/x", "log_path": "/y"}), [])

    def test_tmux_flags_roundtrip(self):
        p = cli.build_parser()
        install_args = p.parse_args(["install", "--tmux", "--tmux-busy-pattern", "Working…"])
        argv = cli.overrides_to_argv(cli.build_overrides(install_args))
        self.assertIn("--tmux", argv)
        self.assertIn("--tmux-busy-pattern", argv)
        watch_args = p.parse_args(["watch"] + argv)
        self.assertTrue(watch_args.tmux)
        self.assertEqual(watch_args.tmux_busy_pattern, "Working…")

    def test_tmux_true_emits_bare_flag_not_value(self):
        argv = cli.overrides_to_argv({"tmux": True})
        self.assertEqual(argv, ["--tmux"])  # not ["--tmux", "True"]

    def test_start_window_flags_roundtrip(self):
        p = cli.build_parser()
        install_args = p.parse_args(["install", "--start-window", "--window-cmd", "claude -p hi"])
        argv = cli.overrides_to_argv(cli.build_overrides(install_args))
        self.assertIn("--start-window", argv)
        self.assertIn("--window-cmd", argv)
        watch_args = p.parse_args(["watch"] + argv)
        self.assertTrue(watch_args.start_window)
        self.assertEqual(watch_args.window_cmd, "claude -p hi")

    def test_start_window_true_emits_bare_flag(self):
        self.assertEqual(cli.overrides_to_argv({"start_window": True}), ["--start-window"])

    def test_skip_dir_flag_repeatable_and_roundtrips(self):
        p = cli.build_parser()
        install_args = p.parse_args(
            ["install", "--skip-dir", "HRManager", "--skip-dir", "D:\\koodaamista\\rag"])
        self.assertEqual(install_args.skip_dirs, ["HRManager", "D:\\koodaamista\\rag"])
        argv = cli.overrides_to_argv(cli.build_overrides(install_args))
        self.assertEqual(argv.count("--skip-dir"), 2)
        watch_args = p.parse_args(["watch"] + argv)
        self.assertEqual(watch_args.skip_dirs, ["HRManager", "D:\\koodaamista\\rag"])


class TestFireCommand(unittest.TestCase):
    def test_fire_dry_run_calls_perform_with_dry_run(self):
        p = cli.build_parser()
        args = p.parse_args(["fire", "--dry-run", "--session", "Job"])
        with mock.patch("claude_continue.cli.action.perform", return_value=["Job"]) as m:
            rc = cli.cmd_fire(args)
        self.assertEqual(rc, 0)
        _, kwargs = m.call_args
        self.assertTrue(kwargs.get("dry_run"))

    def test_fire_real_calls_perform(self):
        p = cli.build_parser()
        args = p.parse_args(["fire"])
        with mock.patch("claude_continue.cli.action.perform", return_value=[]) as m:
            cli.cmd_fire(args)
        _, kwargs = m.call_args
        self.assertFalse(kwargs.get("dry_run"))

    def test_fire_reports_a_closed_limit_gate_instead_of_crashing(self):
        # NothingToResume is not an ActionError, so without its own handler the
        # command dies on an uncaught exception the moment no session happens to be
        # parked on a spent limit — which is most of the time.
        p = cli.build_parser()
        args = p.parse_args(["fire"])
        with mock.patch("claude_continue.cli.action.perform",
                        side_effect=action.NothingToResume("2 not limited")):
            rc = cli.cmd_fire(args)
        self.assertEqual(rc, 0)

    def test_once_reports_a_closed_limit_gate_instead_of_crashing(self):
        p = cli.build_parser()
        args = p.parse_args(["once", "--at", "09:00"])
        with mock.patch("claude_continue.cli.action.perform",
                        side_effect=action.NothingToResume("2 not limited")), \
             mock.patch("claude_continue.cli.watch._sleep_until", return_value="reached"):
            rc = cli.cmd_once(args)
        self.assertEqual(rc, 0)

    def test_require_limit_flags_round_trip_into_the_installed_agent(self):
        # `install` bakes the resolved flags into the plist / scheduled task; an
        # unrepresented flag would silently revert to the default there.
        p = cli.build_parser()
        for flag, expected in (("--no-require-limit", "--no-require-limit"),
                               ("--require-limit", "--require-limit")):
            args = p.parse_args(["install", flag])
            argv = cli.overrides_to_argv(cli.build_overrides(args))
            self.assertIn(expected, argv)


if __name__ == "__main__":
    unittest.main()
