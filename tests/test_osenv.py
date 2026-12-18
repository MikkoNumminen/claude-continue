import os
import unittest
from unittest import mock

import _support  # noqa: F401

from claude_continue import osenv


class TestDetect(unittest.TestCase):
    def test_override_windows(self):
        with mock.patch.dict(os.environ, {osenv.PLATFORM_ENV: "windows"}):
            self.assertEqual(osenv.detect(), "windows")
            self.assertTrue(osenv.is_windows())
            self.assertTrue(osenv.uses_task_scheduler())
            self.assertFalse(osenv.uses_launchd())

    def test_override_wsl(self):
        with mock.patch.dict(os.environ, {osenv.PLATFORM_ENV: "wsl"}):
            self.assertTrue(osenv.is_wsl())
            self.assertTrue(osenv.uses_task_scheduler())

    def test_override_macos(self):
        with mock.patch.dict(os.environ, {osenv.PLATFORM_ENV: "macos"}):
            self.assertTrue(osenv.is_macos())
            self.assertTrue(osenv.uses_launchd())
            self.assertFalse(osenv.uses_task_scheduler())


class TestResolveArgv(unittest.TestCase):
    def test_resolves_on_path(self):
        with mock.patch("claude_continue.osenv.shutil.which", return_value="/usr/local/bin/npx"):
            self.assertEqual(osenv.resolve_argv(["npx", "x"]), ["/usr/local/bin/npx", "x"])

    def test_keeps_unfound(self):
        with mock.patch("claude_continue.osenv.shutil.which", return_value=None):
            self.assertEqual(osenv.resolve_argv(["foo", "x"]), ["foo", "x"])

    def test_windows_wraps_cmd_shim_with_call(self):
        with mock.patch("claude_continue.osenv.shutil.which", return_value="C:\\n\\npx.cmd"), \
             mock.patch.object(osenv.os, "name", "nt"):
            self.assertEqual(osenv.resolve_argv(["npx", "x"]), ["cmd", "/c", "call", "C:\\n\\npx.cmd", "x"])

    def test_empty(self):
        self.assertEqual(osenv.resolve_argv([]), [])


class TestSplitCommand(unittest.TestCase):
    def test_posix_strips_quotes(self):
        with mock.patch.object(osenv.os, "name", "posix"):
            self.assertEqual(osenv.split_command('claude -p "go now"'), ["claude", "-p", "go now"])

    def test_windows_keeps_backslashes_and_strips_quotes(self):
        with mock.patch.object(osenv.os, "name", "nt"):
            self.assertEqual(
                osenv.split_command(r'C:\tools\claude.exe -p "go now"'),
                ["C:\\tools\\claude.exe", "-p", "go now"],
            )


class TestDetachedKwargs(unittest.TestCase):
    def test_posix(self):
        with mock.patch.object(osenv.os, "name", "posix"):
            self.assertEqual(osenv.detached_popen_kwargs(), {"start_new_session": True})

    def test_windows(self):
        with mock.patch.object(osenv.os, "name", "nt"):
            self.assertIn("creationflags", osenv.detached_popen_kwargs())


class TestNoWindowKwargs(unittest.TestCase):
    def test_posix_is_empty(self):
        with mock.patch.object(osenv.os, "name", "posix"):
            self.assertEqual(osenv.no_window_kwargs(), {})

    def test_windows_sets_create_no_window(self):
        with mock.patch.object(osenv.os, "name", "nt"):
            kw = osenv.no_window_kwargs()
        # CREATE_NO_WINDOW so a GUI-spawned console child doesn't flash a window
        self.assertEqual(kw.get("creationflags"), 0x08000000)


class TestPidAlive(unittest.TestCase):
    def test_self_is_alive(self):
        self.assertTrue(osenv.pid_alive(os.getpid()))

    def test_unused_pid_is_dead(self):
        self.assertFalse(osenv.pid_alive(999999))


class TestProcessIdentity(unittest.TestCase):
    def test_access_denied_means_the_process_exists(self):
        self.assertTrue(osenv._denied(5))
        self.assertFalse(osenv._denied(87))  # ERROR_INVALID_PARAMETER: no such pid

    @unittest.skipUnless(os.name == "nt", "the Win32 branch of pid_alive")
    def test_a_process_we_may_not_open_is_alive(self):
        # OpenProcess refused with ERROR_ACCESS_DENIED: the process exists (an
        # elevated watch, another account's). Taking it for gone let a second watch
        # claim the lock beside it.
        k32 = mock.Mock()
        k32.OpenProcess.return_value = 0
        for code, alive in ((5, True), (87, False)):
            with mock.patch("ctypes.WinDLL", return_value=k32), \
                 mock.patch("ctypes.get_last_error", return_value=code, create=True):
                self.assertEqual(osenv.pid_alive(4242), alive)

    def test_own_start_time_is_stable_where_it_is_readable(self):
        first = osenv.process_start_time(os.getpid())
        if first is None:
            self.skipTest("no process start time on this platform")
        self.assertEqual(osenv.process_start_time(os.getpid()), first)


if __name__ == "__main__":
    unittest.main()
