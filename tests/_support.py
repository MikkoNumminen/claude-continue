"""Shared test helpers. Imported first by every test module to put src/ on the path."""

import atexit
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone


class RealMachineTouched(BaseException):
    """Raised when a test reaches a real-machine side effect the sandbox forbids.

    A BaseException on purpose: the code under test wraps its best-effort OS calls
    in ``except Exception`` (winshortcut.unregister, selfremove.remove), which
    would otherwise swallow the alarm and let the test pass after the damage."""


def _sandbox():
    """Point every per-user location the package reads or writes at a private,
    throwaway folder, BEFORE the package is imported (config, lock and launchd
    paths are computed at import time from the home directory).

    Without this a test run on a developer's machine could delete the installed
    app's Start Menu shortcut, drop helper scripts into the shared temp folder,
    reap real ``cc-update-*`` folders, or read real Claude transcripts. The
    registry cannot be redirected, so writing to it raises instead."""
    root = tempfile.mkdtemp(prefix="cc-tests-")
    atexit.register(shutil.rmtree, root, True)
    dirs = {}
    for name in ("home", "appdata", "localappdata", "tmp", "claude"):
        dirs[name] = os.path.join(root, name)
        os.makedirs(dirs[name])
    for key in [k for k in os.environ if k.startswith("CLAUDE_CONTINUE_")]:
        del os.environ[key]
    os.environ.update({
        "HOME": dirs["home"], "USERPROFILE": dirs["home"],
        "APPDATA": dirs["appdata"], "LOCALAPPDATA": dirs["localappdata"],
        "TEMP": dirs["tmp"], "TMP": dirs["tmp"], "TMPDIR": dirs["tmp"],
        "CLAUDE_CONFIG_DIR": dirs["claude"],
    })
    tempfile.tempdir = dirs["tmp"]
    try:
        import winreg
    except ImportError:
        return dirs

    def refuse(name):
        def call(*_a, **_k):
            raise RealMachineTouched("a test called the real winreg.%s" % name)
        return call

    for name in ("CreateKey", "CreateKeyEx", "DeleteKey", "DeleteKeyEx", "DeleteValue",
                 "SetValue", "SetValueEx"):
        if hasattr(winreg, name):
            setattr(winreg, name, refuse(name))
    return dirs


SANDBOX = _sandbox()

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


def _no_real_console_writes():
    """The one primitive that types into a real terminal: a test that forgets to
    inject its own ``inject`` would write into a live session on the dev machine."""
    from claude_continue import winterm

    def refuse(pid, keys):
        raise RealMachineTouched("a test reached the real console injection (pid %s)" % pid)

    winterm._inject_one = refuse
    # Whether a pid still belongs to the listed process is asked of the real OS by
    # default; test pids are made up and may name a real process here. Tests of that
    # check inject their own start times, or put back the real one (kept here) with
    # the OS lookup mocked.
    global REAL_STILL_THE_LISTED_PROCESS
    REAL_STILL_THE_LISTED_PROCESS = winterm.still_the_listed_process
    winterm.still_the_listed_process = lambda pid, listed, **_k: True


_no_real_console_writes()


def _no_network():
    """Tests stay offline. A mock aimed at the wrong function (urlopen after the
    download moved to its own opener) once let a test fetch from GitHub."""
    import socket

    def refuse(*_a, **_k):
        raise RealMachineTouched("network connection from a test")

    socket.socket.connect = refuse
    socket.socket.connect_ex = refuse
    socket.create_connection = refuse


_no_network()

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def fixture(name):
    import json

    with open(os.path.join(FIXTURES, name)) as f:
        return json.load(f)


class FakeClock:
    """A controllable UTC clock whose ``sleep`` advances time."""

    def __init__(self, start):
        self.t = start

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += timedelta(seconds=seconds)


def utc(y, mo, d, h=0, mi=0, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc)
