"""Single-instance pidfile lock for the ``watch`` daemon.

Prevents a manually-started ``watch`` and the launchd-managed one from both
broadcasting. Stale pidfiles (holder process gone) are reclaimed automatically.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from .osenv import pid_alive as _alive
from .osenv import process_start_time as _started

DEFAULT_PIDFILE = Path.home() / ".local" / "state" / "claude-continue" / "watch.pid"

# How long a pidfile may sit empty before it counts as stale. The winner of the
# O_EXCL race writes its pid right after creating the file; a reader landing in
# between used to read "" as stale, delete the winner's lock and take its own, and
# then two watches fired.
_EMPTY_GRACE_S = 5.0


class AlreadyRunning(Exception):
    def __init__(self, pid: int):
        self.pid = pid
        super().__init__(f"another claude-continue watch is already running (pid {pid})")


def _parse(text: str):
    """``(pid, start)`` from a pidfile: ``"<pid>"`` (older builds) or ``"<pid> <start>"``.
    ``(None, None)`` when it holds no pid."""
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
        while True:
            try:
                # Atomic create: only one process can win the O_EXCL race.
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                try:
                    text = self.path.read_text()
                    age = self._clock() - self.path.stat().st_mtime
                except OSError:
                    continue  # vanished in between: try the create again
                pid, start = _parse(text)
                if pid is None and not text.strip() and age < _EMPTY_GRACE_S:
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
            start = self._started(os.getpid())
            with os.fdopen(fd, "w") as f:
                f.write(str(os.getpid()) if start is None else "%d %d" % (os.getpid(), start))
            self._acquired = True
            return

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
