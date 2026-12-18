"""Single-instance pidfile lock for the ``watch`` daemon.

Prevents a manually-started ``watch`` and the launchd-managed one from both
broadcasting. Stale pidfiles (holder process gone) are reclaimed automatically.
"""

from __future__ import annotations

import os
import sys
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
    def __init__(self, pid: int):
        self.pid = pid
        super().__init__(f"another claude-continue watch is already running (pid {pid})")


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
                    text = self.path.read_text()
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
                    raise AlreadyRunning(pid) from None
                # stale or our own pid — drop it and retry the exclusive create
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(fd, "w") as f:
                f.write(str(os.getpid()))
            start = self._started(os.getpid())
            if start is not None:
                try:
                    self.start_path.write_text("%d %d" % (os.getpid(), start))
                except OSError:
                    pass  # then the pid alone is trusted, as for an older build
            self._acquired = True
            return

    def _recorded_start(self, pid):
        try:
            noted_pid, start = _parse(self.start_path.read_text())
        except OSError:
            return None
        return start if noted_pid == pid else None

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            if self.path.exists() and _parse(self.path.read_text())[0] == os.getpid():
                self.path.unlink()
        except OSError:
            pass
        self._acquired = False

    def __enter__(self) -> "PidLock":
        self.acquire()
        return self

    def __exit__(self, *exc) -> None:
        self.release()
