import io
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

import _support  # noqa: F401

from claude_continue import osenv, tasksched


def _cp(rc=0, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


class TestWrapperBody(unittest.TestCase):
    def test_windows_body_is_cmd_script(self):
        inner = ["C:\\Program Files\\cc\\claude-continue.exe", "watch", "--exec", "claude -p 'go'"]
        body = tasksched.wrapper_body(inner, wsl=False)
        self.assertTrue(body.startswith("@echo off"))
        # the full command (with its spaces/quotes) lives inside the wrapper, not in /tr
        self.assertIn("claude-continue.exe", body)
        self.assertIn("--exec", body)

    def test_wsl_body_is_sh_script(self):
        inner = ["claude-continue", "watch", "--exec", "claude -p 'go'"]
        body = tasksched.wrapper_body(inner, wsl=True)
        self.assertTrue(body.startswith("#!/bin/sh"))
        self.assertIn("exec ", body)
        # the spaced/quoted arg is shell-quoted (escape style is shlex's own)
        self.assertIn(shlex.quote("claude -p 'go'"), body)

    def test_windows_body_doubles_percent_and_caret_escapes_operators(self):
        # a config value with cmd metacharacters must not expand (%) or inject (&):
        # % is doubled, and operators are caret-escaped so cmd treats them literally.
        body = tasksched.wrapper_body(["cc.exe", "watch", "--exec", "echo %PATH% & del x"], wsl=False)
        self.assertIn("%%PATH%%", body)        # % doubled (no expansion)
        self.assertIn("^&", body)              # operator caret-escaped (no command split)
        self.assertNotIn(" & ", body)          # no bare operator survives

    def test_windows_body_caret_escapes_embedded_quote_plus_operator(self):
        # the bug a plain \" falls into: an embedded quote flips cmd's quote-state and
        # re-exposes the operator. Caret-escaping keeps & literal regardless.
        body = tasksched.wrapper_body(["cc.exe", 'a" & del x'], wsl=False)
        self.assertIn("^&", body)
        self.assertNotIn(" & ", body)


class TestCmdEscaping(unittest.TestCase):
    def test_argv_quote(self):
        self.assertEqual(tasksched._argv_quote("watch"), '"watch"')
        self.assertEqual(tasksched._argv_quote("a b"), '"a b"')
        self.assertEqual(tasksched._argv_quote('a"b'), '"a\\"b"')          # embedded quote -> \"
        self.assertEqual(tasksched._argv_quote("C:\\d\\"), '"C:\\d\\\\"')  # trailing \ doubled before "

    def test_cmd_arg_caret_escapes_and_doubles_percent(self):
        a = tasksched._cmd_arg("echo %PATH% & del x")
        self.assertIn("%%PATH%%", a)           # % doubled
        self.assertIn("^&", a)                 # operator caret-escaped
        self.assertNotIn(" & ", a)
        self.assertTrue(a.startswith('^"'))    # even the quotes are caret-escaped (no cmd quote-state)

    def test_cmd_command_real_quotes(self):
        self.assertEqual(tasksched._cmd_command(r"C:\Program Files\cc.exe"), '"C:\\Program Files\\cc.exe"')
        self.assertEqual(tasksched._cmd_command("a%b.exe"), '"a%%b.exe"')   # % doubled, real quotes


@unittest.skipUnless(os.name == "nt", "needs real cmd.exe (Windows)")
class TestWrapperRoundTrip(unittest.TestCase):
    def test_args_survive_cmd_intact(self):
        # the authoritative check: run the generated wrapper through REAL cmd.exe and
        # confirm every (adversarial) arg reaches the target exe's argv unchanged, with
        # no operator injection and no % expansion.
        import json
        import shutil
        import sys
        import tempfile
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        dump = os.path.join(d, "dump.py")
        with open(dump, "w") as f:
            f.write("import sys, json\nprint(json.dumps(sys.argv[1:]))\n")
        tricky = [
            'claude -p "hi" & echo PWNED',   # embedded quote + operator (the injection case)
            "Windows Terminal",               # space
            "a%PATH%b",                       # percent (must stay literal)
            "a&b", "c|d", "e>f", "g<h", "i^j", "(k)",  # bare operators
            "C:\\dir\\",                      # trailing backslash
        ]
        inner = [sys.executable, dump] + tricky
        body = tasksched.wrapper_body(inner, wsl=False)
        cmd_path = os.path.join(d, "run.cmd")
        with open(cmd_path, "w", newline="") as f:
            f.write(body)
        proc = subprocess.run(["cmd", "/c", cmd_path], capture_output=True, text=True)
        # exactly one output line (dump.py's JSON) — an injected `& echo PWNED` would
        # add a second line. ("PWNED" itself appears inside the JSON as the arg's literal
        # value, which is correct: the arg was passed through, not executed.)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, "extra output => a command was injected: %r" % proc.stdout)
        self.assertEqual(json.loads(lines[0]), tricky)    # every arg round-trips exactly, intact


class TestTrValue(unittest.TestCase):
    def test_windows_tr_is_quoted_path(self):
        # /tr is the wrapper path, quoted so a spaced install path parses correctly
        self.assertEqual(tasksched.tr_value("C:\\x\\run.cmd", wsl=False, distro=""), '"C:\\x\\run.cmd"')

    def test_windows_tr_quotes_spaced_path(self):
        self.assertEqual(tasksched.tr_value(r"C:\Users\First Last\run.cmd", wsl=False, distro=""),
                         r'"C:\Users\First Last\run.cmd"')

    def test_wsl_tr_invokes_wrapper_via_wsl(self):
        tr = tasksched.tr_value("/home/u/.config/claude-continue/run.sh", wsl=True, distro="Ubuntu")
        self.assertIn("wsl.exe", tr)
        self.assertIn("Ubuntu", tr)
        self.assertIn("run.sh", tr)
        self.assertIn("/bin/sh", tr)

    def test_wsl_tr_without_distro_omits_flag(self):
        tr = tasksched.tr_value("/home/u/run.sh", wsl=True, distro="")
        self.assertIn("wsl.exe", tr)
        self.assertNotIn("-d", tr)


class TestInstall(unittest.TestCase):
    """Against a wrapper path in a temp folder of the test's own, never the
    machine's."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "claude-continue", "run.cmd")
        patcher = mock.patch("claude_continue.tasksched.wrapper_path",
                             return_value=tasksched.Path(self.path))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _install(self, *runs):
        with mock.patch("claude_continue.tasksched._run", side_effect=list(runs)) as run, \
             mock.patch.dict(os.environ, {osenv.PLATFORM_ENV: "windows"}):
            try:
                return tasksched.install(["cc"], ["--buffer", "120"], None), run
            except RuntimeError as e:
                return e, run

    def _unreadable(self, which):
        # _gone can't tell for the names ``which`` picks, by what is on disk (not by
        # call order); every other reading is real
        real = tasksched._gone

        def gone(name):
            return None if which(str(name)) else real(name)
        return gone

    def _moved_aside(self, name):
        # the wrapper's own name, once an old one sits aside
        return name == self.path and any(
            f.endswith(".old") for f in os.listdir(os.path.dirname(self.path)))

    def _old_wrapper(self):
        os.makedirs(os.path.dirname(self.path))
        with open(self.path, "w") as f:
            f.write("old wrapper")

    def _files(self):
        return sorted(os.listdir(os.path.dirname(self.path)))

    def _read(self):
        with open(self.path) as f:
            return f.read()

    def test_calls_schtasks_create_and_puts_the_wrapper_in_place(self):
        tr, run = self._install(_cp(0))
        self.assertEqual(tr, '"%s"' % self.path)   # /tr is quoted (spaced-path safe)
        argv = run.call_args[0][0]
        for token in ("/create", "/tn", tasksched.TASK_NAME, "/tr", "/sc", "onlogon"):
            self.assertIn(token, argv)
        self.assertIn("--buffer", self._read())
        self.assertEqual(self._files(), ["run.cmd"])  # nothing staged left

    @unittest.skipUnless(os.name == "posix", "file modes are POSIX")
    def test_on_wsl_the_wrapper_put_in_place_runs(self):
        with mock.patch("claude_continue.osenv.is_wsl", return_value=True), \
             mock.patch("claude_continue.tasksched._run", return_value=_cp(0)):
            tasksched.install(["cc"], [], None)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o755)
        self.assertEqual(self._files(), ["run.cmd"])

    def test_a_failed_install_leaves_no_wrapper_when_no_task_is_listed(self):
        # a wrapper left marks a task that may be there: every uninstall refused
        err, run = self._install(_cp(1, err="denied"), _cp(0, '"\\Other","N/A"\n'))
        self.assertIsInstance(err, RuntimeError)
        self.assertEqual(self._files(), [])

    def test_a_failed_first_install_keeps_its_wrapper_when_a_task_may_be_there(self):
        # /create timed out (124) or was cut off: it may have made the task, which
        # uninstall finds by its wrapper; the listing failed too
        err, run = self._install(_cp(124, err="timed out"), _cp(1))
        self.assertIsInstance(err, RuntimeError)
        self.assertEqual(self._files(), ["run.cmd"])

    def test_a_failed_reinstall_leaves_the_wrapper_the_old_task_runs(self):
        # an elevated task a listing doesn't show may run it: what it runs is
        # unchanged (it was overwritten, a stricter --require-limit lost)
        self._old_wrapper()
        err, run = self._install(_cp(1, err="denied"))
        self.assertIsInstance(err, RuntimeError)
        self.assertEqual(self._read(), "old wrapper")
        self.assertEqual(self._files(), ["run.cmd"])
        self.assertEqual(run.call_count, 1)  # no task deleted, nothing listed

    def test_the_task_is_created_only_with_its_wrapper_in_place(self):
        # created first, a wrapper that then couldn't be put in place left a task
        # with none (uninstall can't see it) or one running the old settings
        seen = []

        def create(argv, *a, **k):
            seen.append(self._read())
            return _cp(0)

        self._old_wrapper()
        with mock.patch("claude_continue.tasksched._run", side_effect=create), \
             mock.patch.dict(os.environ, {osenv.PLATFORM_ENV: "windows"}):
            tasksched.install(["cc"], ["--buffer", "120"], None)
        self.assertIn("--buffer", seen[0])
        self.assertEqual(self._files(), ["run.cmd"])  # the old one isn't kept aside

    def test_a_write_that_fails_leaves_the_wrapper_whole(self):
        # a flag the code page can't encode emptied the wrapper a task runs
        self._old_wrapper()

        def bad(fd, *a, **k):
            os.close(fd)
            raise UnicodeEncodeError("charmap", "\u2733", 0, 1, "can't encode")

        with mock.patch("os.fdopen", side_effect=bad), \
             mock.patch("claude_continue.tasksched._run") as run:
            with self.assertRaises(UnicodeEncodeError):
                tasksched.install(["cc"], ["--filter", "\u2733"], None)
        run.assert_not_called()
        self.assertEqual(self._read(), "old wrapper")
        self.assertEqual(self._files(), ["run.cmd"])

    def test_a_file_beside_it_is_never_used_or_removed(self):
        # a fixed staging name (run.cmd.new) was written through and then deleted
        self._old_wrapper()
        beside = self.path + ".new"
        with open(beside, "w") as f:
            f.write("not ours")
        self._install(_cp(0))
        self._install(_cp(1, err="denied"))
        with open(beside) as f:
            self.assertEqual(f.read(), "not ours")
        self.assertEqual(self._files(), ["run.cmd", "run.cmd.new"])

    def test_a_wrapper_that_cant_be_put_in_place_changes_nothing(self):
        # the swap fails before any task is asked for
        self._old_wrapper()
        real = os.replace

        def replace(src, dst):
            if str(dst) == self.path and not str(src).endswith(".old"):
                raise PermissionError("in use")
            return real(src, dst)

        with mock.patch("claude_continue.tasksched.os.replace", side_effect=replace):
            err, run = self._install(_cp(0))
        self.assertIn("nothing was changed", str(err))
        run.assert_not_called()
        self.assertEqual(self._read(), "old wrapper")
        self.assertEqual(self._files(), ["run.cmd"])

    def test_a_previous_wrapper_that_cant_be_put_back_is_kept_and_said(self):
        self._old_wrapper()
        real = os.replace

        def replace(src, dst):
            if str(src).endswith(".old"):
                raise PermissionError("in use")
            return real(src, dst)

        with mock.patch("claude_continue.tasksched.os.replace", side_effect=replace):
            err, _run = self._install(_cp(1, err="denied"))
        self.assertIn("couldn't be put back", str(err))
        kept = [f for f in self._files() if f.endswith(".old")]
        self.assertEqual(len(kept), 1)  # never deleted: the message names it
        self.assertIn(kept[0], str(err))
        with open(os.path.join(os.path.dirname(self.path), kept[0])) as f:
            self.assertEqual(f.read(), "old wrapper")

    def test_an_interrupt_as_the_old_wrapper_is_moved_aside_loses_nothing(self):
        # the move returned, then ^C before its flag was set: the copy aside was
        # deleted as an empty reserved name
        self._old_wrapper()
        real = os.replace

        def replace(src, dst):
            real(src, dst)
            if str(dst).endswith(".old"):
                raise KeyboardInterrupt

        with mock.patch("claude_continue.tasksched.os.replace", side_effect=replace), \
             mock.patch("claude_continue.tasksched._run") as run:
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        run.assert_not_called()
        self.assertEqual(self._read(), "old wrapper")
        self.assertEqual(self._files(), ["run.cmd"])

    def test_an_interrupt_as_the_new_wrapper_is_put_in_place_puts_back_the_old(self):
        self._old_wrapper()
        real = os.replace

        def replace(src, dst):
            real(src, dst)
            if str(dst) == self.path and str(src).endswith(".tmp"):
                raise KeyboardInterrupt

        with mock.patch("claude_continue.tasksched.os.replace", side_effect=replace), \
             mock.patch("claude_continue.tasksched._run") as run:
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        run.assert_not_called()  # no task asked for on a wrapper not in place
        self.assertEqual(self._read(), "old wrapper")
        self.assertEqual(self._files(), ["run.cmd"])

    def test_a_first_install_keeps_its_wrapper_when_the_listing_shows_the_task(self):
        err, run = self._install(_cp(1, err="denied"),
                                 _cp(0, '"\\claude-continue","N/A","Ready"\n'))
        self.assertIsInstance(err, RuntimeError)
        self.assertEqual(self._files(), ["run.cmd"])

    def test_a_first_install_cut_off_in_create_keeps_its_wrapper(self):
        # the task may have been made: no listing proves otherwise this soon
        with mock.patch("claude_continue.tasksched._run",
                        side_effect=[KeyboardInterrupt, _cp(0, "")]) as run:
            with self.assertRaises(KeyboardInterrupt):  # an interrupt stays one
                tasksched.install(["cc"], [], None)
        self.assertEqual(self._files(), ["run.cmd"])
        self.assertEqual(run.call_count, 1)  # no listing this soon decides it

    def test_a_first_install_cut_off_as_its_wrapper_lands_leaves_none(self):
        # the move returned, then ^C before any task was asked for: the wrapper
        # was left with no task, and every uninstall refused
        real = os.replace

        def replace(src, dst):
            real(src, dst)
            raise KeyboardInterrupt

        with mock.patch("claude_continue.tasksched.os.replace", side_effect=replace), \
             mock.patch("claude_continue.tasksched._run") as run:
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        run.assert_not_called()
        self.assertEqual(self._files(), [])

    def test_a_kept_wrapper_is_said(self):
        # "install failed" alone, while a task made by a /create that timed out
        # would run the wrapper kept at logon
        err, _run = self._install(_cp(124, err="timed out"))
        self.assertIn("kept at", str(err))
        self.assertIn("uninstall", str(err))

    def test_an_interrupt_with_no_stderr_stays_an_interrupt(self):
        # the windowed build has no stderr: writing to it replaced the interrupt
        self._old_wrapper()
        real = os.replace

        def replace(src, dst):
            if str(src).endswith(".old"):
                raise KeyboardInterrupt
            return real(src, dst)

        with mock.patch("claude_continue.tasksched.os.replace", side_effect=replace), \
             mock.patch("claude_continue.tasksched._run", return_value=_cp(1, err="x")), \
             mock.patch("sys.stderr", None):
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)

    def test_an_interrupt_while_putting_back_never_loses_the_previous_wrapper(self):
        # the clean-up deleted the copy aside whatever had happened to it
        self._old_wrapper()
        real = os.replace

        def replace(src, dst):
            if str(src).endswith(".old"):
                raise KeyboardInterrupt  # a second ^C
            return real(src, dst)

        err = io.StringIO()
        with mock.patch("claude_continue.tasksched.os.replace", side_effect=replace), \
             mock.patch("claude_continue.tasksched._run", return_value=_cp(1, err="x")), \
             mock.patch("sys.stderr", err):
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        kept = [f for f in self._files() if f.endswith(".old")]
        self.assertEqual(len(kept), 1)
        with open(os.path.join(os.path.dirname(self.path), kept[0])) as f:
            self.assertEqual(f.read(), "old wrapper")
        self.assertIn(kept[0], err.getvalue())  # and said where it is

    def test_when_neither_wrapper_can_be_put_in_place_both_are_kept_and_named(self):
        self._old_wrapper()
        real = os.replace

        def replace(src, dst):
            if str(dst) == self.path:
                raise PermissionError("in use")
            return real(src, dst)

        with mock.patch("claude_continue.tasksched.os.replace", side_effect=replace):
            err, run = self._install(_cp(0))
        run.assert_not_called()
        self.assertIn("putting the new wrapper in place failed", str(err))
        self.assertIn("neither wrapper", str(err))
        files = self._files()
        old = [f for f in files if f.endswith(".old")]
        new = [f for f in files if f.endswith(".tmp")]
        self.assertEqual((len(old), len(new)), (1, 1))
        self.assertIn(old[0], str(err))  # where each one is, to move back by hand
        self.assertIn(new[0], str(err))

    def test_a_move_aside_that_fails_leaves_the_wrapper_and_no_reserved_name(self):
        self._old_wrapper()
        real = os.replace

        def replace(src, dst):
            if str(dst).endswith(".old"):
                raise PermissionError("in use")
            return real(src, dst)

        with mock.patch("claude_continue.tasksched.os.replace", side_effect=replace):
            err, run = self._install(_cp(0))
        self.assertIn("moving the old wrapper aside failed", str(err))
        run.assert_not_called()
        self.assertEqual(self._read(), "old wrapper")
        self.assertEqual(self._files(), ["run.cmd"])

    def test_a_move_aside_that_cant_be_read_back_keeps_the_wrapper_whole(self):
        # lexists says False for "can't tell": the empty reservation was then put
        # back over the only previous wrapper, as if the move had happened
        self._old_wrapper()
        real = os.replace

        def replace(src, dst):
            if str(dst).endswith(".old"):
                raise PermissionError("in use")
            return real(src, dst)

        with mock.patch("claude_continue.tasksched.os.replace", side_effect=replace), \
             mock.patch("claude_continue.tasksched._gone",
                        side_effect=self._unreadable(self._moved_aside)):
            err, run = self._install(_cp(0))
        run.assert_not_called()
        self.assertIn("couldn't be read", str(err))
        self.assertEqual(self._read(), "old wrapper")
        old = [f for f in self._files() if f.endswith(".old")]
        self.assertEqual(len(old), 1)
        self.assertIn(old[0], str(err))
        # placing never began: run.cmd is named only as where the previous one is
        d = re.escape(os.path.dirname(self.path) + os.sep)
        self.assertRegex(str(err), r"the previous wrapper is at %s or %srun-[^;,\\/]*\.old, "
                         r"the new one at %srun-[^;,\\/]*\.tmp$" % (re.escape(self.path), d, d))

    def test_a_new_wrapper_that_cant_be_read_back_still_gets_the_old_one_back(self):
        # both moves done, /create failed, the staged name unreadable: the old
        # one was left aside and the new one ran at logon
        self._old_wrapper()
        with mock.patch("claude_continue.tasksched._gone",
                        side_effect=self._unreadable(lambda n: n.endswith(".tmp"))):
            err, _run = self._install(_cp(1, err="denied"))
        self.assertIn("previous wrapper is back", str(err))
        self.assertEqual(self._read(), "old wrapper")

    def test_a_wrapper_whose_presence_cant_be_read_changes_nothing(self):
        # lexists said False for "can't tell": a reinstall was taken for a first
        # one, and the previous wrapper overwritten
        self._old_wrapper()
        with mock.patch("claude_continue.tasksched._gone", return_value=None):
            err, run = self._install(_cp(0))
        self.assertIn("nothing was changed", str(err))
        run.assert_not_called()
        self.assertEqual(self._read(), "old wrapper")
        self.assertEqual(self._files(), ["run.cmd"])

    def test_a_reservation_whose_fstat_fails_is_removed(self):
        self._old_wrapper()
        with mock.patch("claude_continue.tasksched.os.fstat", side_effect=OSError("io")):
            err, run = self._install(_cp(0))
        self.assertIn("nothing was changed", str(err))
        self.assertEqual(self._files(), ["run.cmd"])

    def test_an_old_wrapper_that_cant_go_back_names_where_the_new_one_is(self):
        self._old_wrapper()
        real = os.replace

        def replace(src, dst):
            if str(src).endswith(".old"):
                raise PermissionError("denied")
            return real(src, dst)
        with mock.patch("claude_continue.tasksched.os.replace", side_effect=replace), \
             mock.patch("claude_continue.tasksched._gone",
                        side_effect=self._unreadable(lambda n: n.endswith(".tmp"))):
            err, _run = self._install(_cp(1, err="denied"))
        self.assertIn("task may run it", str(err))
        self.assertIn(self.path, str(err))

    def test_an_unreadable_first_install_says_a_task_may_have_been_made(self):
        with mock.patch("claude_continue.tasksched._gone",
                        side_effect=self._unreadable(lambda n: n.endswith(".tmp"))):
            err, _run = self._install(_cp(124))
        self.assertIn("run uninstall", str(err))

    def test_a_first_install_wrapper_that_cant_be_dropped_before_create_is_said(self):
        with mock.patch("claude_continue.tasksched._schtasks", side_effect=OSError("gone")), \
             mock.patch("claude_continue.tasksched._unlink_quietly"):
            err, _run = self._install(_cp(0))
        self.assertIn("couldn't be deleted", str(err))

    def test_an_interrupt_after_a_create_that_worked_keeps_its_wrapper(self):
        # rc 0 then cut off: a listing that left an elevated task out deleted the
        # wrapper of a task that exists
        class CutOff(int):  # 0, and an interrupt as it is first tested
            cut = []

            def __ne__(self, other):
                if not self.cut:
                    self.cut.append(1)
                    raise KeyboardInterrupt
                return int(self) != other
        proc = _cp(0)
        proc.returncode = CutOff(0)
        with mock.patch("claude_continue.tasksched._run",
                        side_effect=[proc, _cp(0, "")]) as run, \
             mock.patch("sys.stderr", None):
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self._files(), ["run.cmd"])

    def test_a_cut_off_clean_up_names_no_old_wrapper_as_new(self):
        # cut off before anything moved: what is at run.cmd is the previous wrapper
        self._old_wrapper()
        with mock.patch("claude_continue.tasksched._gone", side_effect=KeyboardInterrupt), \
             mock.patch("claude_continue.tasksched._unlink_quietly",
                        side_effect=KeyboardInterrupt), \
             mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        self.assertIn("untouched at %s" % self.path, err.getvalue())
        self.assertNotIn("or %s" % self.path, err.getvalue())  # not named as the new one
        self.assertEqual(self._read(), "old wrapper")

    def test_a_cut_off_clean_up_after_a_failed_move_names_run_cmd_as_the_old_wrapper(self):
        # the move aside failed; cut off while removing the reservation: it said the
        # previous wrapper may be at the empty .old, and the new one at run.cmd
        self._old_wrapper()
        real = os.replace

        def replace(src, dst):
            if str(src) == self.path:
                raise PermissionError("denied")
            return real(src, dst)
        with mock.patch("claude_continue.tasksched.os.replace", side_effect=replace), \
             mock.patch("claude_continue.tasksched._unlink_quietly",
                        side_effect=KeyboardInterrupt), \
             mock.patch("claude_continue.tasksched._run") as run, \
             mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        run.assert_not_called()
        said = err.getvalue()
        self.assertIn("previous wrapper is at %s, or at" % self.path, said)
        self.assertNotIn("or %s" % self.path, said)  # run.cmd is never the new one
        self.assertEqual(self._read(), "old wrapper")

    def test_a_cut_off_after_the_old_wrapper_went_back_names_it_by_the_name_aside(self):
        # /create failed, the old one went back over the new, then cut off: it said
        # the new one may be at run.cmd, which held the only previous wrapper
        self._old_wrapper()
        with mock.patch("claude_continue.tasksched._run", return_value=_cp(1, err="no")), \
             mock.patch("claude_continue.tasksched._unlink_quietly",
                        side_effect=KeyboardInterrupt), \
             mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        self.assertEqual(self._read(), "old wrapper")
        said = err.getvalue()
        d = re.escape(os.path.dirname(self.path) + os.sep)  # the folder may hold , or ;
        self.assertRegex(said, r"previous wrapper is at %srun-[^;,\\/]*\.old, or at %s if "
                         r"that is gone;" % (d, re.escape(self.path)))
        self.assertRegex(said, r"; the new one, if it is still anywhere, at "
                         r"%srun-[^;,\\/]*\.tmp, or at %s while %srun-[^;,\\/]*\.old is there"
                         % (d, re.escape(self.path), d))
        self.assertNotIn("new one at %s" % self.path, said)

    def test_a_cut_off_before_the_old_wrapper_went_back_names_it_aside(self):
        # cut off as the old one goes back: run.cmd is the new one, the .old the
        # previous one, and the note must say so (not the other way round)
        self._old_wrapper()
        real = os.replace

        def replace(src, dst):
            if str(src).endswith(".old"):
                raise KeyboardInterrupt
            return real(src, dst)
        with mock.patch("claude_continue.tasksched._run", return_value=_cp(1, err="no")), \
             mock.patch("claude_continue.tasksched.os.replace", side_effect=replace), \
             mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        self.assertNotEqual(self._read(), "old wrapper")  # run.cmd holds the new one
        old = [f for f in self._files() if f.endswith(".old")]
        self.assertEqual(len(old), 1)
        aside = os.path.join(os.path.dirname(self.path), old[0])
        with open(aside) as f:
            self.assertEqual(f.read(), "old wrapper")
        said = err.getvalue()
        # each clause tied to its wrapper: the old one is at the .old (run.cmd only
        # once that is gone), the new one is at run.cmd while the .old is there
        self.assertRegex(said, r"previous wrapper is at %s, or at %s if that is gone;"
                         % (re.escape(aside), re.escape(self.path)))
        d = re.escape(os.path.dirname(self.path) + os.sep)  # the folder may hold , or ;
        self.assertRegex(said, r"; the new one, if it is still anywhere, at "
                         r"%srun-[^;,\\/]*\.tmp, or at %s while %s is there"
                         % (d, re.escape(self.path), re.escape(aside)))
        self.assertNotIn("new one at %s" % aside, said)  # the .old is never the new one

    def test_an_unreadable_first_install_after_create_worked_says_the_task_was_made(self):
        class CutOff(int):  # 0, and an interrupt as it is first tested
            cut = []

            def __ne__(self, other):
                if not self.cut:
                    self.cut.append(1)
                    raise KeyboardInterrupt
                return int(self) != other
        proc = _cp(0)
        proc.returncode = CutOff(0)
        with mock.patch("claude_continue.tasksched._run", side_effect=[proc]), \
             mock.patch("claude_continue.tasksched._gone",
                        side_effect=self._unreadable(lambda n: n.endswith(".tmp"))), \
             mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        self.assertIn("task was made", err.getvalue())

    def test_a_first_install_cut_off_after_create_worked_says_the_task_was_made(self):
        class CutOff(int):  # 0, and an interrupt as it is first tested
            cut = []

            def __ne__(self, other):
                if not self.cut:
                    self.cut.append(1)
                    raise KeyboardInterrupt
                return int(self) != other
        proc = _cp(0)
        proc.returncode = CutOff(0)
        with mock.patch("claude_continue.tasksched._run", side_effect=[proc]) as run, \
             mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self._files(), ["run.cmd"])
        said = err.getvalue()
        self.assertIn("the new wrapper is kept at %s" % self.path, said)
        self.assertIn("task was made", said)
        self.assertNotIn("may have been made", said)

    def test_a_wrapper_that_cant_be_deleted_after_a_clean_listing_is_said_so(self):
        # it said a task may have been made, and to run uninstall, which refuses
        with mock.patch("claude_continue.tasksched._unlink_quietly"):
            err, _run = self._install(_cp(1, err="denied"), _cp(0, ""))
        self.assertIn("couldn't be deleted", str(err))
        self.assertNotIn("may have been made", str(err))

    def test_a_first_install_cut_off_before_create_runs_leaves_no_wrapper(self):
        # cut off while finding schtasks: it was counted as asked, and kept
        with mock.patch("claude_continue.tasksched._schtasks", side_effect=KeyboardInterrupt), \
             mock.patch("claude_continue.tasksched._run") as run:
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        run.assert_not_called()
        self.assertEqual(self._files(), [])

    def test_a_first_install_interrupt_with_no_stderr_stays_an_interrupt(self):
        with mock.patch("claude_continue.tasksched._run", side_effect=KeyboardInterrupt), \
             mock.patch("sys.stderr", None):
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        self.assertEqual(self._files(), ["run.cmd"])  # kept: /create may have run

    def test_a_wrapper_that_cant_be_written_is_said(self):
        with mock.patch("claude_continue.tasksched._stage_wrapper",
                        side_effect=PermissionError("read-only")):
            err, run = self._install(_cp(0))
        self.assertIn("couldn't write the wrapper", str(err))
        run.assert_not_called()

    def test_an_interrupt_puts_back_the_previous_wrapper(self):
        self._old_wrapper()
        with mock.patch("claude_continue.tasksched._run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                tasksched.install(["cc"], [], None)
        self.assertEqual(self._read(), "old wrapper")
        self.assertEqual(self._files(), ["run.cmd"])


class TestDescribe(unittest.TestCase):
    def test_absent_when_query_fails(self):
        with mock.patch("claude_continue.tasksched._run", return_value=_cp(1)):
            self.assertEqual(tasksched.describe()[0], "absent")

    def test_running(self):
        with mock.patch("claude_continue.tasksched._run", return_value=_cp(0, "TaskName: x\nStatus: Running\n")):
            self.assertEqual(tasksched.describe()[0], "running")

    def test_installed_when_ready(self):
        with mock.patch("claude_continue.tasksched._run", return_value=_cp(0, "Status: Ready\n")):
            self.assertEqual(tasksched.describe()[0], "installed")


class TestUninstall(unittest.TestCase):
    def test_deletes_task_and_removes_wrapper(self):
        wp = mock.Mock()
        with mock.patch("claude_continue.tasksched._run", return_value=_cp(0)) as run, \
             mock.patch("claude_continue.tasksched.wrapper_path", return_value=wp):
            self.assertTrue(tasksched.uninstall())
        self.assertIn("/delete", run.call_args[0][0])
        wp.unlink.assert_called_once()

    def test_no_task_is_false(self):
        listing = _cp(0, '"\\Other","N/A","Ready"\n"\\claude-continue-old","N/A","Ready"\n')
        wp = mock.Mock()
        wp.exists.return_value = False
        with mock.patch("claude_continue.tasksched._run", side_effect=[_cp(1), listing]) as run, \
             mock.patch("claude_continue.tasksched.wrapper_path", return_value=wp):
            self.assertFalse(tasksched.uninstall())
        self.assertIn("/query", run.call_args_list[1][0][0])  # a listing that ran
        wp.unlink.assert_called_once()

    def test_a_timed_out_delete_and_listing_raise(self):
        with mock.patch("claude_continue.tasksched._run",
                        side_effect=[_cp(124, "", "timed out"), _cp(124, "", "timed out")]), \
             mock.patch("claude_continue.tasksched.wrapper_path", return_value=mock.Mock()):
            with self.assertRaises(RuntimeError):
                tasksched.uninstall()

    def test_a_task_the_listing_leaves_out_but_a_wrapper_marks_raises(self):
        # a task made elevated can be missing from a listing the user may run
        wp = mock.Mock()
        wp.exists.return_value = True
        wp.__str__ = lambda _self: r"C:\cfg\run.cmd"
        with mock.patch("claude_continue.tasksched._run",
                        side_effect=[_cp(1, "", "denied"), _cp(0, '"\\Other","N/A","Ready"\n')]), \
             mock.patch("claude_continue.tasksched.wrapper_path", return_value=wp):
            with self.assertRaises(RuntimeError) as cm:
                tasksched.uninstall()
        wp.unlink.assert_not_called()
        # the way out when the task is in fact gone (deleted by hand)
        self.assertIn(r"delete C:\cfg\run.cmd and run this again", str(cm.exception))
        self.assertNotIn("..", str(cm.exception))

    def test_output_in_another_code_page_is_read(self):
        # schtasks.exe under WSL answers in the console code page: not UTF-8
        with mock.patch("claude_continue.tasksched.subprocess.run") as run:
            tasksched._run(["schtasks.exe"])
        self.assertEqual(run.call_args.kwargs.get("errors"), "replace")

    def test_a_listing_that_fails_is_not_no_task(self):
        # "denied" and "not there" look the same to a query of one task, and a
        # listing that didn't run proves nothing: the task may still be there.
        wp = mock.Mock()
        with mock.patch("claude_continue.tasksched._run",
                        side_effect=[_cp(1, "", "Access is denied."), _cp(1, "", "denied")]), \
             mock.patch("claude_continue.tasksched.wrapper_path", return_value=wp):
            with self.assertRaises(RuntimeError):
                tasksched.uninstall()
        wp.unlink.assert_not_called()

    def test_a_delete_that_fails_on_a_task_that_is_there_raises(self):
        # "Access is denied" read as "no task": the CLI said nothing was installed,
        # and Remove deleted the app under a task that still runs it.
        wp = mock.Mock()
        results = [_cp(1, "", "ERROR: Access is denied."),
                   _cp(0, '"\\claude-continue","N/A","Running"\n')]
        with mock.patch("claude_continue.tasksched._run", side_effect=results), \
             mock.patch("claude_continue.tasksched.wrapper_path", return_value=wp):
            with self.assertRaisesRegex(RuntimeError, "Access is denied"):
                tasksched.uninstall()
        wp.unlink.assert_not_called()  # the task still runs it


if __name__ == "__main__":
    unittest.main()
