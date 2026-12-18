import os
import tempfile
import unittest
from pathlib import Path

import _support  # noqa: F401

from claude_continue.lock import AlreadyRunning, PidLock


class TestPidLock(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = Path(self.dir) / "watch.pid"

    def tearDown(self):
        try:
            if self.path.exists():
                self.path.unlink()
            os.rmdir(self.dir)
        except OSError:
            pass

    def test_acquire_writes_pid_and_release_removes(self):
        lock = PidLock(self.path)
        lock.acquire()
        self.assertEqual(self.path.read_text().split()[0], str(os.getpid()))
        lock.release()
        self.assertFalse(self.path.exists())

    def test_refuses_when_other_process_alive(self):
        # liveness injected: a real pid's fate (the parent's, 999999's) is the
        # machine's business, and Windows maps 999999 onto 999996 anyway
        self.path.write_text("4242")
        with self.assertRaises(AlreadyRunning):
            PidLock(self.path, alive=lambda pid: pid == 4242, started=lambda pid: None).acquire()

    def test_reclaims_stale_pidfile(self):
        self.path.write_text("4242")  # not a live pid
        lock = PidLock(self.path, alive=lambda pid: False)
        lock.acquire()  # should not raise
        self.assertEqual(self.path.read_text().split()[0], str(os.getpid()))

    def test_reclaims_own_pid(self):
        self.path.write_text(str(os.getpid()))
        PidLock(self.path).acquire()  # no raise
        self.assertEqual(self.path.read_text().split()[0], str(os.getpid()))

    def test_a_freshly_created_empty_pidfile_is_held_not_stolen(self):
        # Another process won the O_EXCL create and has not written its pid yet. Taking
        # the empty file as stale let both watches run and both fire.
        self.path.write_text("")
        naps = []
        clock = [self.path.stat().st_mtime]

        def nap(s):
            naps.append(s)
            clock[0] += s
            if len(naps) == 3:  # the other process finishes its write
                self.path.write_text("4242 7")

        lock = PidLock(self.path, alive=lambda pid: pid == 4242, started=lambda pid: 7,
                       clock=lambda: clock[0], nap=nap)
        with self.assertRaises(AlreadyRunning):
            lock.acquire()
        self.assertEqual(len(naps), 3)
        self.assertEqual(self.path.read_text(), "4242 7")  # never deleted

    def test_an_old_empty_pidfile_is_stale(self):
        self.path.write_text("")
        os.utime(self.path, (0, 0))
        PidLock(self.path, nap=lambda s: self.fail("waited on a long-dead empty file")).acquire()
        self.assertEqual(self.path.read_text().split()[0], str(os.getpid()))

    def test_a_reused_pid_does_not_hold_the_lock(self):
        # The holder was killed without releasing; Windows later gave its pid to an
        # unrelated process. The recorded start time no longer matches.
        self.path.write_text("4242 1000")
        lock = PidLock(self.path, alive=lambda pid: True,
                       started=lambda pid: 2000 if pid == 4242 else None)
        lock.acquire()  # no AlreadyRunning
        self.assertEqual(self.path.read_text().split()[0], str(os.getpid()))

    def test_the_same_process_still_holds_it(self):
        self.path.write_text("4242 1000")
        lock = PidLock(self.path, alive=lambda pid: True, started=lambda pid: 1000)
        with self.assertRaises(AlreadyRunning):
            lock.acquire()

    def test_a_pidfile_from_an_older_build_still_holds(self):
        self.path.write_text("4242")
        with self.assertRaises(AlreadyRunning):
            PidLock(self.path, alive=lambda pid: True, started=lambda pid: 2000).acquire()

    def test_context_manager(self):
        with PidLock(self.path):
            self.assertTrue(self.path.exists())
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
