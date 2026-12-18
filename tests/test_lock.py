import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import _support  # noqa: F401

from claude_continue.lock import AlreadyRunning, PidLock


class TestPidLock(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = Path(self.dir) / "watch.pid"

    def tearDown(self):
        try:
            for leftover in (self.path, Path(str(self.path) + ".lock"),
                             Path(str(self.path) + ".start")):
                if leftover.exists():
                    leftover.unlink()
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

    def test_a_pidfile_of_undecodable_bytes_is_stale(self):
        # A crash or a disk error mid-write: every later watch died on a decoding
        # error naming no file. Read as no pid, it is reclaimed like any stale one.
        self.path.write_bytes(b"\xff\xfe\x81")
        lock = PidLock(self.path, alive=lambda pid: True)
        lock.acquire()
        self.assertEqual(self.path.read_text().split()[0], str(os.getpid()))
        # a start file of such bytes neither stops the claim nor the release
        Path(str(self.path) + ".start").write_bytes(b"\xff\xfe")
        lock.release()
        self.assertFalse(self.path.exists())

    def test_a_garbled_start_file_beside_a_live_holder_is_no_crash(self):
        # The pidfile names a live holder; its start file is garbled: read as no
        # start, the holder stands (AlreadyRunning), not a decoding error.
        self.path.write_text("4242")
        Path(str(self.path) + ".start").write_bytes(b"\xff\xfe\x81")
        with self.assertRaises(AlreadyRunning):
            PidLock(self.path, alive=lambda pid: pid == 4242, started=lambda pid: None).acquire()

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

    def test_an_empty_pidfile_dated_in_the_future_is_stale(self):
        # The clock went back after a crash between create and write: waiting for it
        # to pass the file's date could take hours, with the GUI saying "watching".
        self.path.write_text("")
        future = self.path.stat().st_mtime + 3600
        os.utime(self.path, (future, future))
        PidLock(self.path, nap=lambda s: self.fail("waited on a future-dated file")).acquire()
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
        with self.assertRaises(AlreadyRunning) as e:
            lock.acquire()
        # the message says where the lock is, to check or clear it by hand
        self.assertIn(str(self.path), str(e.exception))

    def test_the_pidfile_stays_readable_by_older_builds(self):
        # They read it with int(): "<pid> <start>" was stale to them, so they deleted
        # it and ran a second watch beside this one.
        lock = PidLock(self.path, started=lambda pid: 1234)
        lock.acquire()
        self.addCleanup(lock.release)
        self.assertEqual(int(self.path.read_text().strip()), os.getpid())
        self.assertEqual(Path(str(self.path) + ".start").read_text(), "%d 1234" % os.getpid())

    def test_a_reused_pid_is_told_apart_by_the_start_file(self):
        self.path.write_text("4242")
        Path(str(self.path) + ".start").write_text("4242 1000")
        lock = PidLock(self.path, alive=lambda pid: True,
                       started=lambda pid: 2000 if pid == 4242 else None)
        lock.acquire()  # the start time differs: not the holder
        self.assertEqual(self.path.read_text().strip(), str(os.getpid()))

    def test_a_start_file_older_than_the_pidfile_is_ignored(self):
        # Left by a crashed holder whose pid number a live older build (no start file)
        # now holds: read as that build's, it made the build look like a reused pid.
        start = Path(str(self.path) + ".start")
        start.write_text("4242 1000")
        os.utime(start, (1000, 1000))
        self.path.write_text("4242")
        with self.assertRaises(AlreadyRunning):
            PidLock(self.path, alive=lambda pid: True, started=lambda pid: 2000).acquire()

    def test_release_drops_the_start_file_before_the_pidfile(self):
        # The other way round, a watch claiming in between had its start file deleted.
        lock = PidLock(self.path, started=lambda pid: 1234)
        lock.acquire()
        order = []
        real = Path.unlink

        def spy(p, *a, **kw):
            order.append(p.name)
            return real(p, *a, **kw)

        with mock.patch.object(Path, "unlink", spy):
            lock.release()
        self.assertEqual(order, ["watch.pid.start", "watch.pid"])

    def test_release_takes_its_start_file_along(self):
        lock = PidLock(self.path, started=lambda pid: 1234)
        lock.acquire()
        lock.release()
        self.assertFalse(Path(str(self.path) + ".start").exists())

    @unittest.skipUnless(hasattr(os, "symlink") and os.name != "nt", "a POSIX link")
    def test_the_start_file_is_not_written_through_a_link(self):
        target = Path(self.dir) / "someone-elses"
        target.write_text("keep")
        self.addCleanup(lambda: target.exists() and target.unlink())
        os.symlink(target, str(self.path) + ".start")
        lock = PidLock(self.path, started=lambda pid: 1234)
        lock.acquire()
        self.addCleanup(lock.release)
        self.assertEqual(target.read_text(), "keep")

    def test_a_start_file_left_by_another_pid_is_ignored(self):
        self.path.write_text("4242")
        Path(str(self.path) + ".start").write_text("777 1000")
        with self.assertRaises(AlreadyRunning):  # the pid alone is trusted
            PidLock(self.path, alive=lambda pid: True, started=lambda pid: 2000).acquire()

    def test_a_pidfile_from_an_older_build_still_holds(self):
        self.path.write_text("4242")
        with self.assertRaises(AlreadyRunning):
            PidLock(self.path, alive=lambda pid: True, started=lambda pid: 2000).acquire()

    def _hold_guard(self):
        f = open(str(self.path) + ".lock", "a+")
        self.addCleanup(f.close)
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)

            def let_go():
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            def let_go():
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return let_go

    def test_waits_while_another_process_is_claiming(self):
        # Two contenders could read the same stale pidfile; the second then deleted the
        # first one's fresh lock and both watches fired. The check-and-claim now runs
        # under an OS lock, so a contender waits for the other to finish.
        self.path.write_text("4242 7")  # stale: 4242 is not alive
        let_go = self._hold_guard()
        naps = []

        def nap(s):
            naps.append(s)
            self.assertEqual(self.path.read_text(), "4242 7")  # untouched while held
            if len(naps) == 2:
                let_go()

        lock = PidLock(self.path, alive=lambda pid: False, nap=nap)
        lock.acquire()
        self.addCleanup(lock.release)
        self.assertEqual(len(naps), 2)
        self.assertEqual(int(self.path.read_text().split()[0]), os.getpid())

    def test_gives_up_on_a_guard_that_never_comes_free(self):
        self._hold_guard()
        clock = [0.0]

        def nap(s):
            clock[0] += 1.0

        with self.assertRaises(OSError):
            PidLock(self.path, alive=lambda pid: False, clock=lambda: clock[0],
                    nap=nap).acquire()
        self.assertFalse(self.path.exists())

    def test_an_unreadable_pidfile_is_an_error_not_a_spin(self):
        self.path.write_text("4242 7")
        from unittest import mock
        reads = []

        def denied(*a, **k):
            reads.append(1)
            if len(reads) > 50:
                raise AssertionError("spinning")
            raise PermissionError("denied")

        with mock.patch.object(Path, "read_bytes", denied):
            with self.assertRaises(PermissionError):
                PidLock(self.path, alive=lambda pid: True).acquire()
        self.assertEqual(len(reads), 1)

    def test_context_manager(self):
        with PidLock(self.path):
            self.assertTrue(self.path.exists())
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
