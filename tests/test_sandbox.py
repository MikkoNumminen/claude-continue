"""The test run's own isolation (tests/_support.py): no test may reach the real
per-user folders, the shared temp folder or the registry of the machine it runs on."""

import os
import tempfile
import unittest

import _support

from claude_continue import config, limits, lock, winshortcut


class TestSandbox(unittest.TestCase):
    def test_per_user_paths_point_into_the_sandbox(self):
        home = _support.SANDBOX["home"]
        self.assertTrue(str(config.CONFIG_PATH).startswith(home))
        self.assertTrue(str(lock.DEFAULT_PIDFILE).startswith(home))
        self.assertTrue(winshortcut.start_menu_lnk_path().startswith(_support.SANDBOX["appdata"]))
        self.assertEqual(str(limits.transcript_root()),
                         os.path.join(_support.SANDBOX["claude"], "projects"))

    def test_temp_files_land_in_the_sandbox(self):
        self.assertEqual(tempfile.gettempdir(), _support.SANDBOX["tmp"])

    def test_no_claude_continue_environment_leaks_in(self):
        self.assertEqual([k for k in os.environ if k.startswith("CLAUDE_CONTINUE_")], [])

    @unittest.skipUnless(os.name == "nt", "the registry exists only on Windows")
    def test_the_real_registry_cannot_be_written(self):
        import winreg
        with self.assertRaises(_support.RealMachineTouched):
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, r"SOFTWARE\cc-tests-never-exists")

    @unittest.skipUnless(os.name == "nt", "the registry exists only on Windows")
    def test_unregister_unpatched_is_caught_not_swallowed(self):
        # winshortcut.unregister() swallows every Exception; the alarm must get through.
        from unittest import mock
        with mock.patch.object(winshortcut.update, "is_frozen", return_value=True), \
                self.assertRaises(_support.RealMachineTouched):
            winshortcut.unregister()

    def test_real_console_injection_is_refused(self):
        from claude_continue import winterm
        with self.assertRaises(_support.RealMachineTouched):
            winterm.continue_instances("continue", instances=[("claude", "4242")],
                                       is_alive=lambda pid: True)


class TestOffline(unittest.TestCase):
    def test_a_network_connection_is_caught(self):
        import socket
        with self.assertRaises(_support.RealMachineTouched):
            socket.create_connection(("192.0.2.1", 443), timeout=0.1)


if __name__ == "__main__":
    unittest.main()
