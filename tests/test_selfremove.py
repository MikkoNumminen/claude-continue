import os
import shutil
import tempfile
import unittest
from unittest import mock

import _support  # noqa: F401

from claude_continue import selfremove, update


class TestSelfDeleteScripts(unittest.TestCase):
    def test_macos_script_waits_then_rms_and_self_deletes(self):
        s = selfremove.macos_self_delete_script("/Applications/claude-continue.app", 1234)
        self.assertIn("kill -0 1234", s)                       # wait for our process
        self.assertIn("[ $i -lt 100 ]", s)                     # ...but bounded (no infinite wait)
        self.assertIn("rm -rf /Applications/claude-continue.app", s)
        self.assertIn('rm -f "$0"', s)                         # delete the helper itself
        self.assertTrue(s.endswith(update._SH_DELETE_SELF_AND_FOLDER))  # and its folder

    def test_macos_script_quotes_spacey_path(self):
        s = selfremove.macos_self_delete_script("/Applications/My App.app", 1)
        self.assertIn("'/Applications/My App.app'", s)         # shlex.quote

    def test_windows_script_polls_pid_then_rmdirs(self):
        # target is the one-dir install FOLDER, removed with rmdir /S /Q
        s = selfremove.windows_self_delete_script(r"C:\app", pid=4321)
        self.assertIn('tasklist /FI "PID eq 4321"', s)   # poll our PID (capped loop)
        self.assertIn("goto ccwait", s)
        self.assertIn("waitfor /t 1 ", s)                # per-iteration delay
        self.assertIn("if errorlevel 1 goto cctick", s)  # failed tasklist keeps waiting, no premature del
        self.assertNotIn("timeout", s)                   # doesn't delay window-less
        self.assertNotIn("ping", s)
        self.assertIn(r'rmdir /S /Q "C:\app"', s)
        self.assertIn('cd /d "%TEMP%"', s)               # never CWD the dir we're deleting
        self.assertIn('del "%~f0"', s)

    def test_windows_script_retries_delete(self):
        # the tree stays locked until the bootstrap+child exit -> a 2nd attempt
        s = selfremove.windows_self_delete_script(r"C:\app", pid=1, wait_s=4)
        self.assertIn("if %_i% GEQ 4 ", s)               # wait_s is the poll cap
        self.assertEqual(s.count(r'rmdir /S /Q "C:\app"'), 2)

    def test_spawn_self_delete_refuses_cmd_unsafe_path(self):
        # a '%' (or other cmd-unsafe char) in the bundle path would corrupt the
        # emitted .cmd -> refuse, mirroring the swap helper's _assert_swap_safe_path.
        with mock.patch.object(selfremove.osenv, "is_macos", return_value=False):
            with self.assertRaises(selfremove.update.UpdateError):
                selfremove._spawn_self_delete(r"C:\50%done\cc.exe")

    def test_spawn_self_delete_refuses_a_temp_folder_cmd_would_split(self):
        # `cmd /c <path>` leaves a path with no space unquoted: '&' in the profile
        # folder (legal in an account name) ran two other commands, the app stayed,
        # and Remove said it was going. Refused before any folder is made.
        with mock.patch.object(selfremove.osenv, "is_macos", return_value=False), \
             mock.patch.object(selfremove.update, "assert_app_only_folder"), \
             mock.patch.object(selfremove.tempfile, "gettempdir",
                               return_value=r"C:\Users\A&B\AppData\Local\Temp"), \
             mock.patch.object(selfremove.update, "private_script_path") as made, \
             mock.patch("claude_continue.selfremove.subprocess.Popen") as popen:
            with self.assertRaises(selfremove.update.UpdateError):
                selfremove._spawn_self_delete(r"C:\app")
        made.assert_not_called()
        popen.assert_not_called()

    def test_windows_spawn_runs_from_temp_not_target_dir(self):
        # the helper must NOT inherit the install dir as its CWD, or Windows blocks
        # the rmdir of that very directory -> spawn it with cwd=%TEMP%.
        with mock.patch.object(selfremove.osenv, "is_macos", return_value=False), \
             mock.patch.object(selfremove.osenv, "no_window_kwargs", return_value={}), \
             mock.patch.object(selfremove.update, "assert_app_only_folder"), \
             mock.patch("claude_continue.selfremove.subprocess.Popen") as popen:
            selfremove._spawn_self_delete(r"C:\app")
        argv, kwargs = popen.call_args
        prefix = 'cmd /d /v:off /s /c ""'
        self.assertTrue(argv[0].startswith(prefix) and argv[0].endswith('""'))
        script = argv[0][len(prefix):-2]
        self.assertTrue(script.endswith("claude-continue-remove.cmd"))
        self.assertTrue(os.path.isfile(script))  # the one written, not just a shape
        self.assertEqual(kwargs.get("cwd"), tempfile.gettempdir())


class TestAFileGoneInBetween(unittest.TestCase):
    def test_is_not_a_failure(self):
        # the window's watch drops its own pidfile as Remove runs: not "couldn't delete"
        logged = []
        d = tempfile.mkdtemp()  # (a path of the test's own, whatever is mocked)
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch("claude_continue.winshortcut.unregister"), \
             mock.patch.object(selfremove.scheduler, "uninstall", return_value=True), \
             mock.patch.object(selfremove, "leftover_paths", return_value=[]), \
             mock.patch.object(selfremove, "leftover_files", return_value=[os.path.join(d, "watch.pid")]), \
             mock.patch.object(selfremove, "_remove_plain_file",
                               side_effect=FileNotFoundError("gone")), \
             mock.patch.object(selfremove, "removal_target", return_value=None):
            selfremove.remove(purge_config=True, logger=lambda *a: logged.append(a))
        self.assertEqual(logged, [])


class TestASettingsFolderThatStays(unittest.TestCase):
    def test_is_a_failure_not_deleted(self):
        # rmtree(ignore_errors=True) never raises: a file in use left the folder
        # in place, and it was reported as deleted.
        logged = []
        d = tempfile.mkdtemp()  # (a path of the test's own, whatever is mocked)
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch("claude_continue.winshortcut.unregister"), \
             mock.patch.object(selfremove.scheduler, "uninstall", return_value=True), \
             mock.patch.object(selfremove, "leftover_paths",
                               return_value=[os.path.join(d, "cfg")]), \
             mock.patch.object(selfremove, "leftover_files", return_value=[]), \
             mock.patch.object(selfremove.os.path, "isdir", return_value=True), \
             mock.patch.object(selfremove.shutil, "rmtree"), \
             mock.patch.object(selfremove.os.path, "exists", return_value=True), \
             mock.patch.object(selfremove, "removal_target", return_value=None):
            summary = selfremove.remove(purge_config=True, logger=lambda *a: logged.append(a))
        self.assertEqual(summary["deleted"], [])
        self.assertEqual(len(logged), 1)


class TestOnlyTheAppsOwnFolderIsDeleted(unittest.TestCase):
    """The helper runs rmdir /S /Q on the exe's folder. An exe unpacked into
    Downloads or the Desktop took every other file there with it."""

    def _folder(self, *extra):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        open(os.path.join(d, "claude-continue.exe"), "w").close()
        os.mkdir(os.path.join(d, "_internal"))
        for name in extra:
            open(os.path.join(d, name), "w").close()
        return d

    def _spawn(self, folder):
        with mock.patch.object(selfremove.osenv, "is_macos", return_value=False), \
             mock.patch.object(selfremove.osenv, "no_window_kwargs", return_value={}), \
             mock.patch("claude_continue.selfremove.subprocess.Popen") as popen:
            selfremove._spawn_self_delete(folder)
        return popen

    def test_a_folder_shared_with_other_files_is_refused(self):
        folder = self._folder("notes.txt")
        with self.assertRaises(selfremove.update.UpdateError) as caught:
            self._spawn(folder)
        self.assertIn("notes.txt", str(caught.exception))

    def test_the_apps_own_folder_is_scheduled(self):
        self.assertTrue(self._spawn(self._folder()).called)

    def test_remove_reports_the_bundle_as_not_scheduled(self):
        folder = self._folder("notes.txt")
        with mock.patch("claude_continue.winshortcut.unregister"), \
             mock.patch.object(selfremove.scheduler, "uninstall", return_value=True), \
             mock.patch.object(selfremove, "leftover_paths", return_value=[]), \
             mock.patch.object(selfremove, "removal_target", return_value=folder), \
             mock.patch.object(selfremove.osenv, "is_macos", return_value=False), \
             mock.patch("claude_continue.selfremove.subprocess.Popen") as popen:
            summary = selfremove.remove(purge_config=False)
        self.assertFalse(summary["bundle_scheduled"])
        popen.assert_not_called()
        self.assertTrue(os.path.exists(os.path.join(folder, "notes.txt")))


    def test_the_app_is_kept_when_a_step_before_it_failed(self):
        # DECISION U28: an agent that couldn't be removed still points at the app.
        folder = self._folder()
        logged = []
        with mock.patch("claude_continue.winshortcut.unregister"), \
             mock.patch.object(selfremove.scheduler, "uninstall",
                               side_effect=OSError("access denied")), \
             mock.patch.object(selfremove, "leftover_paths", return_value=[]), \
             mock.patch.object(selfremove, "removal_target", return_value=folder), \
             mock.patch.object(selfremove, "_spawn_self_delete") as spawn:
            summary = selfremove.remove(purge_config=False,
                                        logger=lambda *a: logged.append(a[0] % a[1:]))
        spawn.assert_not_called()
        self.assertFalse(summary["bundle_scheduled"])
        self.assertTrue(summary["kept"])
        # the keep is said by the front ends, not logged as another failure
        self.assertEqual(logged, ["agent removal failed: access denied"])

    def test_the_settings_are_kept_for_an_agent_that_stays(self):
        # DECISION U28: the agent runs with them (on WSL its wrapper is among them)
        with mock.patch("claude_continue.winshortcut.unregister"), \
             mock.patch.object(selfremove.scheduler, "uninstall",
                               side_effect=RuntimeError("denied")), \
             mock.patch.object(selfremove, "leftover_paths",
                               side_effect=AssertionError("settings were to be deleted")), \
             mock.patch.object(selfremove, "leftover_files",
                               side_effect=AssertionError("locks were to be deleted")), \
             mock.patch.object(selfremove, "removal_target", return_value=None):
            # (no paths are handed out: were the guard gone, nothing real is deleted)
            summary = selfremove.remove(purge_config=True)
        self.assertTrue(summary["kept_settings"])
        self.assertEqual(summary["deleted"], [])


class TestRemovalTarget(unittest.TestCase):
    def test_source_has_no_target(self):
        with mock.patch.object(selfremove.update, "is_frozen", return_value=False):
            self.assertIsNone(selfremove.removal_target())

    def test_frozen_macos_returns_bundle(self):
        with mock.patch.object(selfremove.update, "is_frozen", return_value=True), \
             mock.patch.object(selfremove.osenv, "is_macos", return_value=True), \
             mock.patch.object(selfremove.update, "macos_bundle_path",
                               return_value="/Applications/claude-continue.app"):
            self.assertEqual(selfremove.removal_target(), "/Applications/claude-continue.app")

    def test_frozen_windows_returns_install_dir(self):
        # one-dir Windows: the removal unit is the whole install FOLDER, not the exe
        with mock.patch.object(selfremove.update, "is_frozen", return_value=True), \
             mock.patch.object(selfremove.osenv, "is_macos", return_value=False), \
             mock.patch.object(selfremove.update, "_install_dir", return_value=r"C:\app"):
            self.assertEqual(selfremove.removal_target(), r"C:\app")


class TestLeftoverPaths(unittest.TestCase):
    def test_the_lock_guard_is_removed_with_the_rest(self):
        from claude_continue.lock import DEFAULT_PIDFILE
        self.assertIn(str(DEFAULT_PIDFILE) + ".lock", selfremove.leftover_files())

    def test_backup_notes_go_once_the_backup_is_gone_but_a_kept_backup_stays(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        exe = os.path.join(d, "app", "claude-continue.exe")
        os.makedirs(os.path.dirname(exe))
        old = os.path.join(d, "app.old")
        with mock.patch.object(selfremove.update, "is_frozen", return_value=True), \
             mock.patch.object(selfremove.osenv, "is_windows", return_value=True), \
             mock.patch.object(selfremove.sys, "executable", exe):
            gone = selfremove.leftover_files()
            os.makedirs(old)
            kept = selfremove.leftover_files()
        notes = {os.path.realpath(old) + update._OLD_DONE_SUFFIX,
                 os.path.realpath(old) + update._OLD_TOLD_SUFFIX}
        self.assertTrue(notes <= set(gone))
        self.assertFalse(notes & set(kept))
        self.assertNotIn(os.path.realpath(old), kept)


class TestOnlyPlainFilesGoByName(unittest.TestCase):
    def test_a_folder_named_like_a_note_is_left_alone(self):
        # C:\\Tools\\app.old.done could be anyone's folder; it was rmtree'd.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        theirs = os.path.join(d, "app.old.done")
        os.makedirs(os.path.join(theirs, "keep"))
        note = os.path.join(d, "watch.pid.lock")
        open(note, "w").close()
        with mock.patch.object(selfremove.scheduler, "uninstall", return_value=True), \
             mock.patch.object(selfremove, "leftover_paths", return_value=[]), \
             mock.patch.object(selfremove, "leftover_files", return_value=[theirs, note]), \
             mock.patch.object(selfremove.update, "is_frozen", return_value=False), \
             mock.patch("claude_continue.winshortcut.unregister"):
            summary = selfremove.remove(purge_config=True)
        self.assertTrue(os.path.isdir(os.path.join(theirs, "keep")))
        self.assertFalse(os.path.exists(note))
        self.assertEqual(summary["deleted"], [note])


class TestRemove(unittest.TestCase):
    # All paths are mocked to temp dirs — these never touch the real config/logs.
    # remove() also drops the Start Menu shortcut and the App Paths registry key, which
    # on a Windows developer machine are the INSTALLED app's: never let a test reach them.
    def setUp(self):
        patcher = mock.patch("claude_continue.winshortcut.unregister")
        self.unregister = patcher.start()
        self.addCleanup(patcher.stop)

    def test_drops_the_shortcut_through_the_patched_unregister(self):
        with mock.patch.object(selfremove.scheduler, "uninstall", return_value=True), \
             mock.patch.object(selfremove, "leftover_paths", return_value=[]), \
             mock.patch.object(selfremove.update, "is_frozen", return_value=False):
            selfremove.remove(purge_config=False)
        self.unregister.assert_called_once_with()

    def test_removes_agent_and_config_no_bundle_from_source(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cfgdir = os.path.join(tmp, "cfg")
        os.makedirs(cfgdir)
        logfile = os.path.join(tmp, "cc.log")
        open(logfile, "w").close()
        with mock.patch.object(selfremove.scheduler, "uninstall", return_value=True) as un, \
             mock.patch.object(selfremove, "leftover_paths", return_value=[cfgdir, logfile]), \
             mock.patch.object(selfremove.update, "is_frozen", return_value=False), \
             mock.patch.object(selfremove, "_spawn_self_delete") as spawn:
            summary = selfremove.remove(purge_config=True)
        un.assert_called_once()
        self.assertTrue(summary["agent_removed"])
        self.assertFalse(os.path.exists(cfgdir))   # config dir deleted
        self.assertFalse(os.path.exists(logfile))  # log deleted
        self.assertIsNone(summary["bundle"])
        spawn.assert_not_called()                  # from source: nothing to self-delete

    def test_frozen_spawns_self_delete(self):
        with mock.patch.object(selfremove.scheduler, "uninstall", return_value=False), \
             mock.patch.object(selfremove, "leftover_paths", return_value=[]), \
             mock.patch.object(selfremove, "removal_target",
                               return_value="/Applications/claude-continue.app"), \
             mock.patch.object(selfremove, "_spawn_self_delete") as spawn:
            summary = selfremove.remove(purge_config=False)
        spawn.assert_called_once_with("/Applications/claude-continue.app")
        self.assertEqual(summary["bundle"], "/Applications/claude-continue.app")
        self.assertTrue(summary["bundle_scheduled"])   # helper launched -> scheduled

    def test_spawn_failure_marks_not_scheduled(self):
        # if the detached helper can't launch, bundle_scheduled stays False so the
        # caller can warn instead of falsely reporting a clean removal
        with mock.patch.object(selfremove.scheduler, "uninstall", return_value=True), \
             mock.patch.object(selfremove, "leftover_paths", return_value=[]), \
             mock.patch.object(selfremove, "removal_target",
                               return_value="/Applications/claude-continue.app"), \
             mock.patch.object(selfremove, "_spawn_self_delete", side_effect=OSError("read-only")):
            summary = selfremove.remove()              # must not raise
        self.assertEqual(summary["bundle"], "/Applications/claude-continue.app")
        self.assertFalse(summary["bundle_scheduled"])

    def test_unsafe_bundle_path_leaves_bundle_not_scheduled(self):
        # a cmd-unsafe install path (e.g. C:\50%done\cc.exe) must NOT spawn a corrupt
        # delete helper -> the guard raises UpdateError, remove() catches it, leaves
        # the bundle, and reports bundle_scheduled=False rather than crashing.
        with mock.patch.object(selfremove.scheduler, "uninstall", return_value=True), \
             mock.patch.object(selfremove, "leftover_paths", return_value=[]), \
             mock.patch.object(selfremove, "removal_target", return_value=r"C:\50%done\cc.exe"), \
             mock.patch.object(selfremove.osenv, "is_macos", return_value=False):
            summary = selfremove.remove()              # must not raise
        self.assertEqual(summary["bundle"], r"C:\50%done\cc.exe")
        self.assertFalse(summary["bundle_scheduled"])

    def test_purge_false_keeps_config(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cfgdir = os.path.join(tmp, "cfg")
        os.makedirs(cfgdir)
        with mock.patch.object(selfremove.scheduler, "uninstall", return_value=True), \
             mock.patch.object(selfremove, "leftover_paths", return_value=[cfgdir]), \
             mock.patch.object(selfremove.update, "is_frozen", return_value=False), \
             mock.patch.object(selfremove, "_spawn_self_delete"):
            selfremove.remove(purge_config=False)
        self.assertTrue(os.path.exists(cfgdir))    # purge_config=False keeps it

    def test_agent_failure_does_not_raise(self):
        with mock.patch.object(selfremove.scheduler, "uninstall", side_effect=RuntimeError("boom")), \
             mock.patch.object(selfremove, "leftover_paths", return_value=[]), \
             mock.patch.object(selfremove.update, "is_frozen", return_value=False), \
             mock.patch.object(selfremove, "_spawn_self_delete"):
            summary = selfremove.remove()             # must not raise mid-teardown
        self.assertFalse(summary["agent_removed"])


if __name__ == "__main__":
    unittest.main()
