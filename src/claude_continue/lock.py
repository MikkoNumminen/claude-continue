"""Single-instance pidfile lock for the ``watch`` daemon.

Prevents a manually-started ``watch`` and the launchd-managed one from both
broadcasting. Stale pidfiles (holder process gone) are reclaimed automatically.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from typing import IO, Optional

from .osenv import pid_alive as _alive
from .osenv import process_start_time as _started

DEFAULT_PIDFILE = Path.home() / ".local" / "state" / "claude-continue" / "watch.pid"

# How long a pidfile may sit empty before it counts as stale. The winner of the
# O_EXCL race writes its pid right after creating the file; a reader landing in
# between used to read "" as stale, delete the winner's lock and take its own, and
# then two watches fired. A file dated in the future (the clock went back) isn't
# "fresh": waiting for the clock to pass it could take hours.
_EMPTY_GRACE_S = 5.0


# How long acquire() waits for another process to finish its own check-and-claim.
_GUARD_WAIT_S = 10.0


class _Guard:
    """An OS file lock on ``<pidfile>.lock``, held only while one process looks at the
    pidfile and claims it. Two processes could both read the same stale pidfile; the
    first removed it and created its own, then the second removed THAT and created
    another, and two watches fired. Under the guard the second one reads the first
    one's live pid instead. The kernel drops the lock when its holder dies, so it can
    never go stale itself. The file is never deleted: a new file would be a new lock."""

    def __init__(self, path: Path, *, clock, nap):
        self.path = Path(str(path) + ".lock")
        self._clock = clock
        self._nap = nap
        self._f: Optional[IO[str]] = None

    def __enter__(self):
        f = open(self.path, "a+")
        deadline = self._clock() + _GUARD_WAIT_S
        while not _try_lock(f):
            if self._clock() >= deadline:
                f.close()
                raise OSError("timed out waiting for %s" % self.path)
            self._nap(0.05)
        self._f = f
        return self

    def __exit__(self, *exc):
        f, self._f = self._f, None
        if f is None:
            return
        try:
            _unlock(f)
        finally:
            f.close()


if sys.platform == "win32":  # spelled so the type checker picks the branch
    import msvcrt

    def _try_lock(f) -> bool:
        f.seek(0)
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(f) -> None:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(f) -> bool:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(f) -> None:
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


class AlreadyRunning(Exception):
    def __init__(self, pid: int, pidfile=None):
        self.pid = pid
        # Named, so that a lock held by a pid this account can't look into (a reused
        # pid now owned by a protected process) can be checked and cleared by hand.
        where = "" if pidfile is None else "; its lock is %s" % pidfile
        super().__init__(f"another claude-continue watch is already running (pid {pid}){where}")


def _read(path) -> str:
    """A pidfile's or start file's text. Only ASCII digits are ever written: other
    bytes (a crash or a disk error mid-write) read as no pid, so the file is stale,
    rather than a decoding error that every later watch would die on."""
    return path.read_bytes().decode("ascii", "replace")


def _parse(text: str):
    """``(pid, start)`` from a pidfile (``"<pid>"``) or its start file
    (``"<pid> <start>"``). ``(None, None)`` when it holds no pid."""
    parts = text.split()
    try:
        pid = int(parts[0])
    except (IndexError, ValueError):
        return (None, None)
    try:
        start = int(parts[1])
    except (IndexError, ValueError):
        start = None
    return (pid, start)


class PidLock:
    """``alive``, ``started``, ``clock`` and ``nap`` are injectable for tests."""

    def __init__(self, path: Path = DEFAULT_PIDFILE, *, alive=None, started=None,
                 clock=time.time, nap=time.sleep):
        self.path = Path(path)
        # The holder's start time lives beside the pidfile, not in it: builds before
        # it read the pidfile with int(), took "<pid> <start>" for stale, deleted it
        # and ran a second watch. Tied to its pid, so one left by another is ignored.
        self.start_path = Path(str(path) + ".start")
        self._acquired = False
        self._alive = alive or _alive
        self._started = started or _started
        self._clock = clock
        self._nap = nap

    def _holder(self, pid, start) -> bool:
        """Whether ``pid`` is a live process that is the one that wrote the file.
        Windows reuses pids: a pidfile left by a watch that was killed (the GUI's
        worker is a daemon thread, Task Scheduler's end-task skips ``finally``) named
        some unrelated process sooner or later, and every Start then refused with
        "already running" until the file was deleted by hand. The start time the
        holder recorded tells the two apart wherever the platform reports it."""
        if pid == os.getpid() or not self._alive(pid):
            return False
        if start is None:
            return True  # written by an older build, or no start time here: trust the pid
        now_start = self._started(pid)
        return now_start is None or now_start == start

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _Guard(self.path, clock=self._clock, nap=self._nap):
            self._claim()

    def _claim(self) -> None:
        while True:
            try:
                # Atomic create: only one process can win the O_EXCL race.
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                try:
                    text = _read(self.path)
                    age = self._clock() - self.path.stat().st_mtime
                except FileNotFoundError:
                    continue  # vanished in between: try the create again
                pid, start = _parse(text)
                if pid is not None and start is None:
                    start = self._recorded_start(pid)
                if pid is None and not text.strip() and 0 <= age < _EMPTY_GRACE_S:
                    self._nap(0.1)  # another process is between create and write
                    continue
                if pid is not None and self._holder(pid, start):
                    raise AlreadyRunning(pid, self.path) from None
                # stale or our own pid — drop it and retry the exclusive create
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, "w") as f:
                f.write(str(os.getpid()))
            self._note_start(self._started(os.getpid()))
            self._acquired = True
            return

    def _note_start(self, start) -> None:
        """Write the start file after the pidfile (so it is never older than the one
        it describes), through a file of its own replaced into place: a link at that
        name is replaced, not written through. With no start time, an old start file
        is removed. Best effort: without it the pid alone is trusted."""
        try:
            if start is None:
                self._drop_start_file()
                return
            fd, tmp = tempfile.mkstemp(prefix=self.start_path.name + ".",
                                       dir=str(self.start_path.parent))
            try:
                with os.fdopen(fd, "w") as f:
                    f.write("%d %d" % (os.getpid(), start))
                os.replace(tmp, self.start_path)
            except OSError:
                os.unlink(tmp)
                raise
        except OSError:
            pass

    def _drop_start_file(self) -> None:
        try:
            self.start_path.unlink()
        except FileNotFoundError:
            pass

    def _recorded_start(self, pid):
        """The start time noted for ``pid``, only from a start file at least as new as
        the pidfile: one left behind by an earlier holder of that pid number (a
        crash) would make a live older build, which writes no start file, look like
        a reused pid, and a second watch would start."""
        try:
            noted_pid, start = _parse(_read(self.start_path))
            if os.stat(self.start_path).st_mtime_ns < os.stat(self.path).st_mtime_ns:
                return None
        except OSError:
            return None
        return start if noted_pid == pid else None

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            # The start file first: while our pidfile exists no one else can claim
            # and write theirs, which we would otherwise delete.
            try:
                if _parse(_read(self.start_path))[0] == os.getpid():
                    self._drop_start_file()
            except OSError:
                pass
            if self.path.exists() and _parse(_read(self.path))[0] == os.getpid():
                self.path.unlink()
        except OSError:
            pass
        self._acquired = False

    def __enter__(self) -> "PidLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()
