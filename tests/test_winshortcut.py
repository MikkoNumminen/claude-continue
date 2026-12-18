import os
import sys
import unittest
from unittest import mock

import _support  # noqa: F401

from claude_continue import winshortcut as ws


class TestPaths(unittest.TestCase):
    def test_start_menu_lnk_path_uses_appdata(self):
        with mock.patch.dict(os.environ, {"APPDATA": os.path.join("X:", "Roaming")}):
            p = ws.start_menu_lnk_path()
        self.assertTrue(p.startswith(os.path.join("X:", "Roaming")))
        self.assertIn("Start Menu", p)
        self.assertTrue(p.endswith("claude-continue.lnk"))


class TestPsScript(unittest.TestCase):
    def test_has_target_workdir_save(self):
        s = ws.powershell_create_shortcut_script(r"C:\sm\cc.lnk", r"D:\app\claude-continue.exe", r"D:\app")
        self.assertIn("CreateShortcut('C:\\sm\\cc.lnk')", s)
        self.assertIn("$s.TargetPath='D:\\app\\claude-continue.exe'", s)
        self.assertIn("$s.WorkingDirectory='D:\\app'", s)
        self.assertIn("$s.Save()", s)

    def test_escapes_single_quotes(self):
        # a path with a single quote must be doubled so it can't break the PS literal
        s = ws.powershell_create_shortcut_script(r"C:\a'b\cc.lnk", r"D:\o'k\claude-continue.exe", r"D:\o'k")
        # a profile folder with a typographic apostrophe is quoted too
        t = ws.powershell_create_shortcut_script("C:\\Users\\O’Brien\\cc.lnk", "D:\\a.exe", "D:\\")
        self.assertIn("CreateShortcut('C:\\Users\\O’’Brien\\cc.lnk')", t)
        self.assertIn("'C:\\a''b\\cc.lnk'", s)
        self.assertIn("'D:\\o''k\\claude-continue.exe'", s)


class TestEnsureRegistered(unittest.TestCase):
    def _patches(self, *, enabled=True, registered=None, lnk_exists=False):
        return [
            mock.patch.object(ws, "_enabled", return_value=enabled),
            mock.patch.object(ws, "_registered_target", return_value=registered),
            mock.patch.object(ws, "_set_app_paths"),
            mock.patch.object(ws, "_powershell", return_value="powershell"),
            mock.patch.object(ws.os.path, "exists", return_value=lnk_exists),
            mock.patch.object(ws.os, "makedirs"),
            mock.patch.object(ws.osenv, "no_window_kwargs", return_value={}),
            mock.patch.object(ws.subprocess, "Popen"),
        ]

    def test_noop_when_not_enabled(self):
        with mock.patch.object(ws, "_enabled", return_value=False), \
             mock.patch.object(ws, "_set_app_paths") as sap, \
             mock.patch.object(ws.subprocess, "Popen") as popen:
            ws.ensure_registered(target="/app/claude-continue.exe")
        sap.assert_not_called()
        popen.assert_not_called()

    def test_registers_when_missing(self):
        ps = self._patches(registered=None, lnk_exists=False)
        with ps[0], ps[1], ps[2] as sap, ps[3], ps[4], ps[5], ps[6], ps[7] as popen:
            ws.ensure_registered(target="/app/claude-continue.exe")
        sap.assert_called_once_with("/app/claude-continue.exe", "/app")
        popen.assert_called_once()
        argv = popen.call_args.args[0]
        self.assertEqual(argv[0], "powershell")
        self.assertIn("-Command", argv)
        self.assertIn("/app/claude-continue.exe", argv[-1])  # the script targets the live exe

    def test_noop_when_already_current(self):
        # already registered at this exact path AND the .lnk exists -> do nothing
        ps = self._patches(registered="/app/claude-continue.exe", lnk_exists=True)
        with ps[0], ps[1], ps[2] as sap, ps[3], ps[4], ps[5], ps[6], ps[7] as popen:
            ws.ensure_registered(target="/app/claude-continue.exe")
        sap.assert_not_called()
        popen.assert_not_called()

    def test_reregisters_when_target_changed(self):
        # the install moved (registered path != live exe) -> re-register, even though
        # the .lnk file still exists
        ps = self._patches(registered="/old/claude-continue.exe", lnk_exists=True)
        with ps[0], ps[1], ps[2] as sap, ps[3], ps[4], ps[5], ps[6], ps[7] as popen:
            ws.ensure_registered(target="/new/claude-continue.exe")
        sap.assert_called_once_with("/new/claude-continue.exe", "/new")
        popen.assert_called_once()

    def test_reregisters_when_lnk_missing_even_if_registry_current(self):
        # registry says current, but the user deleted the .lnk -> recreate it
        ps = self._patches(registered="/app/claude-continue.exe", lnk_exists=False)
        with ps[0], ps[1], ps[2], ps[3], ps[4], ps[5], ps[6], ps[7] as popen:
            ws.ensure_registered(target="/app/claude-continue.exe")
        popen.assert_called_once()

    def test_never_raises(self):
        # every step blows up -> ensure_registered swallows it all (inner guards)
        with mock.patch.object(ws, "_enabled", return_value=True), \
             mock.patch.object(ws, "_registered_target", side_effect=RuntimeError("boom")), \
             mock.patch.object(ws, "_set_app_paths", side_effect=RuntimeError("boom")), \
             mock.patch.object(ws.os.path, "exists", return_value=False), \
             mock.patch.object(ws.os, "makedirs"), \
             mock.patch.object(ws.osenv, "no_window_kwargs", return_value={}), \
             mock.patch.object(ws.subprocess, "Popen", side_effect=OSError("nope")):
            ws.ensure_registered(target="/app/claude-continue.exe")  # must not raise

    def test_outer_guard_swallows_failure_before_inner_blocks(self):
        # a failure on the path BEFORE the inner try-blocks (here: building the lnk
        # path) is caught ONLY by the outer belt-and-suspenders guard. Without it the
        # exception would propagate and wedge the GUI — so this pins that guard.
        with mock.patch.object(ws, "_enabled", return_value=True), \
             mock.patch.object(ws, "start_menu_lnk_path", side_effect=RuntimeError("boom")), \
             mock.patch.object(ws, "_set_app_paths") as sap, \
             mock.patch.object(ws.subprocess, "Popen") as popen:
            ws.ensure_registered(target="/app/claude-continue.exe")  # must not raise
        sap.assert_not_called()   # blew up before reaching registration
        popen.assert_not_called()


class TestUnregister(unittest.TestCase):
    def test_removes_lnk_and_app_paths_key_on_windows(self):
        # Inject a FAKE winreg so the test never touches the real registry (it runs on
        # Windows CI too, where an unmocked DeleteKey would delete a real HKCU key),
        # and assert both the .lnk removal and the App Paths key deletion happen.
        fake = mock.MagicMock()
        fake.HKEY_CURRENT_USER = "HKCU"
        with mock.patch.object(ws.osenv, "is_windows", return_value=True), \
             mock.patch.object(ws.update, "is_frozen", return_value=True), \
             mock.patch.object(ws.os.path, "exists", return_value=True), \
             mock.patch.object(ws.os, "remove") as rm, \
             mock.patch.dict(sys.modules, {"winreg": fake}):
            ws.unregister()
        rm.assert_called_once()
        fake.DeleteKey.assert_called_once_with("HKCU", ws._APP_PATHS_KEY)

    def test_noop_off_windows(self):
        with mock.patch.object(ws.osenv, "is_windows", return_value=False), \
             mock.patch.object(ws.os, "remove") as rm:
            ws.unregister()
        rm.assert_not_called()

    def test_a_run_from_source_leaves_the_installed_apps_shortcut(self):
        fake = mock.MagicMock()
        with mock.patch.object(ws.osenv, "is_windows", return_value=True), \
             mock.patch.object(ws.update, "is_frozen", return_value=False), \
             mock.patch.object(ws.os, "remove") as rm, \
             mock.patch.dict(sys.modules, {"winreg": fake}):
            ws.unregister()
        rm.assert_not_called()
        fake.DeleteKey.assert_not_called()

    def test_unregister_never_raises_when_lnk_remove_fails(self):
        with mock.patch.object(ws.osenv, "is_windows", return_value=True), \
             mock.patch.object(ws.update, "is_frozen", return_value=True), \
             mock.patch.object(ws.os.path, "exists", return_value=True), \
             mock.patch.object(ws.os, "remove", side_effect=OSError("locked")), \
             mock.patch.dict(sys.modules, {"winreg": mock.MagicMock()}):
            ws.unregister()  # must not raise


if __name__ == "__main__":
    unittest.main()
