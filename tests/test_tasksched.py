import os
import shlex
import shutil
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


class TestWrapperWrite(unittest.TestCase):
    def test_a_write_that_fails_leaves_the_wrapper_there_whole(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "claude-continue", "run.cmd")
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write("old wrapper")
        def write_text(self, *a, **k):
            # as the real one does: the file is opened (emptied), then encoding fails
            open(str(self), "w").close()
            raise UnicodeEncodeError("charmap", "\u2733", 0, 1, "can't encode")

        with mock.patch("claude_continue.tasksched.wrapper_path",
                        return_value=tasksched.Path(path)), \
             mock.patch.object(tasksched.Path, "write_text", autospec=True,
                               side_effect=write_text):
            with self.assertRaises(UnicodeEncodeError):
                tasksched._write_wrapper(["cc"], ["--filter", "\u2733"])
        with open(path) as f:
            self.assertEqual(f.read(), "old wrapper")
        self.assertEqual(os.listdir(os.path.dirname(path)), ["run.cmd"])


class TestInstall(unittest.TestCase):
    def _no_wrapper(self):
        # never the machine's own wrapper: install reads (and may restore or drop) it
        wp = mock.Mock()
        wp.__str__ = lambda _self: "/no/such/run.cmd"  # lexists: not there
        return mock.patch("claude_continue.tasksched.wrapper_path", return_value=wp), wp

    def test_calls_schtasks_create(self):
        patch_wp, _wp = self._no_wrapper()
        with patch_wp, \
             mock.patch("claude_continue.tasksched._write_wrapper", return_value="C:\\x\\run.cmd"), \
             mock.patch("claude_continue.tasksched._run", return_value=_cp(0)) as run, \
             mock.patch.dict(os.environ, {osenv.PLATFORM_ENV: "windows"}):
            tr = tasksched.install(["cc"], ["--buffer", "120"], None)
        self.assertEqual(tr, '"C:\\x\\run.cmd"')   # /tr is now quoted (spaced-path safe)
        argv = run.call_args[0][0]
        for token in ("/create", "/tn", tasksched.TASK_NAME, "/tr", "/sc", "onlogon"):
            self.assertIn(token, argv)

    def test_raises_on_failure(self):
        patch_wp, wp = self._no_wrapper()
        with patch_wp, \
             mock.patch("claude_continue.tasksched._write_wrapper", return_value="x"), \
             mock.patch("claude_continue.tasksched._run", return_value=_cp(1, err="denied")):
            with self.assertRaises(RuntimeError):
                tasksched.install(["cc"], [], None)
        # the listing failed too: nothing shows there is no task, so it stays
        wp.unlink.assert_not_called()

    def test_a_failed_install_drops_its_wrapper_when_no_task_is_listed(self):
        # a wrapper left by a failed install made every later uninstall refuse
        wp = mock.Mock()
        wp.__str__ = lambda _self: "/no/such/run.cmd"  # none before this attempt
        none = _cp(0, '"\\Other","N/A","Ready"\n')
        with mock.patch("claude_continue.tasksched._write_wrapper", return_value="x"), \
             mock.patch("claude_continue.tasksched.wrapper_path", return_value=wp), \
             mock.patch("claude_continue.tasksched._run",
                        side_effect=[_cp(1, err="denied"), none]):
            with self.assertRaises(RuntimeError):
                tasksched.install(["cc"], [], None)
        wp.unlink.assert_called_once()

    def test_a_failed_reinstall_never_drops_the_wrapper_that_was_there(self):
        # an elevated task a listing doesn't show may run it
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        there = os.path.join(d, "run.cmd")
        open(there, "w").close()
        wp = mock.Mock()
        wp.__str__ = lambda _self: there
        with mock.patch("claude_continue.tasksched._write_wrapper", return_value="x"), \
             mock.patch("claude_continue.tasksched.wrapper_path", return_value=wp), \
             mock.patch("claude_continue.tasksched._run",
                        side_effect=[_cp(1, err="denied"), _cp(0, "")]) as run:
            with self.assertRaises(RuntimeError):
                tasksched.install(["cc"], [], None)
        wp.unlink.assert_not_called()
        self.assertEqual(run.call_count, 1)  # no listing even asked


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
