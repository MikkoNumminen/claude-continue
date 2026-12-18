import hashlib
import json
import http.client
import os
import ssl
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import zipfile
from unittest import mock

import _support  # noqa: F401

from claude_continue import osenv, update



def _script_of(command: str) -> str:
    """The helper path in a command line from update.cmd_script_command."""
    prefix, suffix = 'cmd /d /v:off /s /c ""', '""'
    assert command.startswith(prefix) and command.endswith(suffix), command
    return command[len(prefix):-len(suffix)]

class _ForcePlatform:
    def __init__(self, plat):
        self.plat = plat

    def __enter__(self):
        self._old = os.environ.get(osenv.PLATFORM_ENV)
        os.environ[osenv.PLATFORM_ENV] = self.plat
        return self

    def __exit__(self, *exc):
        if self._old is None:
            os.environ.pop(osenv.PLATFORM_ENV, None)
        else:
            os.environ[osenv.PLATFORM_ENV] = self._old


class _FakeResp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self, *a):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _opener(payload):
    def op(req, timeout=None):
        return _FakeResp(payload)
    return op


def _raising_opener(exc):
    def op(req, timeout=None):
        raise exc
    return op


_ASSETS = [
    ("claude-continue-macos-arm64.zip", "https://x/macos.zip"),
    ("claude-continue-windows-x64.zip", "https://x/win.zip"),
]


class TestVersionCompare(unittest.TestCase):
    def test_newer(self):
        self.assertTrue(update.is_newer("v0.4.0", "0.3.0"))
        self.assertTrue(update.is_newer("v1.0.0", "0.9.9"))

    def test_not_newer(self):
        self.assertFalse(update.is_newer("v0.3.0", "0.3.0"))
        self.assertFalse(update.is_newer("v0.2.0", "0.3.0"))

    def test_prerelease_tail_ignored(self):
        self.assertFalse(update.is_newer("v0.0.0-citest", "0.3.0"))

    def test_equal_despite_different_length(self):
        # 1.0 and 1.0.0 are the same version, not an upgrade either way
        self.assertFalse(update.is_newer("1.0", "1.0.0"))
        self.assertFalse(update.is_newer("1.0.0", "1.0"))

    def test_longer_only_newer_when_greater(self):
        self.assertTrue(update.is_newer("1.0.1", "1.0"))
        self.assertFalse(update.is_newer("1.0", "1.0.1"))


class TestAssetSelection(unittest.TestCase):
    def test_macos(self):
        with _ForcePlatform("macos"):
            self.assertEqual(update.asset_for_platform(_ASSETS), ("claude-continue-macos-arm64.zip", "https://x/macos.zip"))

    def test_windows(self):
        with _ForcePlatform("windows"):
            self.assertEqual(update.asset_for_platform(_ASSETS), ("claude-continue-windows-x64.zip", "https://x/win.zip"))

    def test_linux_has_no_asset(self):
        with _ForcePlatform("linux"):
            self.assertEqual(update.asset_for_platform(_ASSETS), (None, None))

    def test_macos_skips_sidecars(self):
        # .zip.sha256 / .zip.blockmap must not be mistaken for the build
        assets = [
            ("claude-continue-macos-arm64.zip.sha256", "u1"),
            ("claude-continue-macos-arm64.zip.blockmap", "u2"),
            ("claude-continue-macos-arm64.zip", "u3"),
        ]
        with _ForcePlatform("macos"):
            self.assertEqual(update.asset_for_platform(assets), ("claude-continue-macos-arm64.zip", "u3"))

    def test_windows_skips_sha_sidecar(self):
        assets = [
            ("claude-continue-windows-x64.zip.sha256", "u1"),
            ("claude-continue-windows-x64.zip", "u2"),
        ]
        with _ForcePlatform("windows"):
            self.assertEqual(update.asset_for_platform(assets), ("claude-continue-windows-x64.zip", "u2"))

    def test_windows_skips_macos_zip(self):
        # both assets are .zip now; the windows build must match on the "windows" tag,
        # never grab the macOS zip.
        with _ForcePlatform("windows"):
            self.assertEqual(update.asset_for_platform(_ASSETS),
                             ("claude-continue-windows-x64.zip", "https://x/win.zip"))


class TestCheck(unittest.TestCase):
    def test_newer_available(self):
        with _ForcePlatform("macos"):
            info = update.check(opener=_opener({"tag_name": "v0.9.0", "assets": [
                {"name": n, "browser_download_url": u} for n, u in _ASSETS]}), current="0.3.0")
        self.assertTrue(info.newer)
        self.assertEqual(info.latest, "v0.9.0")
        self.assertEqual(info.asset_name, "claude-continue-macos-arm64.zip")
        self.assertIsNone(info.error)

    def test_up_to_date(self):
        with _ForcePlatform("macos"):
            info = update.check(opener=_opener({"tag_name": "v0.3.0", "assets": []}), current="0.3.0")
        self.assertFalse(info.newer)

    def test_error_is_reported_not_raised(self):
        info = update.check(opener=_raising_opener(OSError("network down")), current="0.3.0")
        self.assertIsNotNone(info.error)
        self.assertFalse(info.newer)
        self.assertIsNone(info.latest)

    def test_malformed_asset_skipped_not_raised(self):
        # an asset missing name/url must be skipped, not KeyError out of check()
        # (its docstring promises "Never raises").
        with _ForcePlatform("windows"):
            info = update.check(opener=_opener({"tag_name": "v9.9.9", "assets": [
                {"label": "broken"},  # no name / browser_download_url
                {"name": "claude-continue-windows-x64.zip", "browser_download_url": "u", "digest": "sha256:x"},
            ]}), current="0.1.0")
        self.assertIsNone(info.error)
        self.assertEqual(info.asset_name, "claude-continue-windows-x64.zip")

    def test_non_dict_release_payload_reported_not_raised(self):
        # the GitHub API returning a non-object (e.g. a list) must surface via .error,
        # not raise AttributeError out of check().
        info = update.check(opener=_opener([]), current="0.1.0")
        self.assertIsNotNone(info.error)

    def test_null_release_body_reported_not_raised(self):
        # a JSON `null` body decodes to None -> must surface via .error, not raise
        # AssertionError (the loop breaks with no exception but no data).
        info = update.check(opener=_opener(None), current="0.1.0")
        self.assertIsNotNone(info.error)


class _FlakyOpener:
    """Fails the first `fail_times` calls with `exc`, then serves `payload`."""
    def __init__(self, fail_times, payload, exc):
        self.fail_times = fail_times
        self.payload = payload
        self.exc = exc
        self.calls = 0

    def __call__(self, req, timeout=None):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.exc
        return _FakeResp(self.payload)


class TestCheckRetry(unittest.TestCase):
    def _http504(self):
        import urllib.error
        return urllib.error.HTTPError("http://x", 504, "Gateway Timeout", {}, None)

    def test_transient_then_success(self):
        op = _FlakyOpener(2, {"tag_name": "v9.9.9", "assets": []}, self._http504())
        with _ForcePlatform("macos"):
            info = update.check(opener=op, current="0.0.0", sleep=lambda *_: None)
        self.assertEqual(op.calls, 3)            # 2 × 504, then success
        self.assertEqual(info.latest, "v9.9.9")
        self.assertIsNone(info.error)

    def test_transient_exhausts_then_reports(self):
        op = _FlakyOpener(99, {}, self._http504())
        info = update.check(opener=op, current="0.0.0", attempts=2, sleep=lambda *_: None)
        self.assertEqual(op.calls, 2)            # bounded by attempts
        self.assertIsNotNone(info.error)

    def test_non_transient_not_retried(self):
        op = _FlakyOpener(99, {}, ValueError("malformed"))
        info = update.check(opener=op, current="0.0.0", attempts=3, sleep=lambda *_: None)
        self.assertEqual(op.calls, 1)            # ValueError isn't transient -> no retry
        self.assertIsNotNone(info.error)


class TestWindowsDirSwapScript(unittest.TestCase):
    def test_moves_dir_then_robocopies_relaunch_selfdelete(self):
        s = update.windows_dir_swap_script(r"C:\app", r"C:\tmp\extracted\claude-continue", relaunch=True, pid=4321)
        # the running build's DLLs are locked, so move the whole dir aside, then
        # robocopy the new tree in (cross-volume safe).
        self.assertIn(r'move /Y "C:\app" "C:\app.old"', s)
        self.assertIn(r'robocopy "C:\tmp\extracted\claude-continue" "C:\app"', s)
        self.assertIn(r'start "" "C:\app\claude-continue.exe"', s)   # relaunch the exe inside the dir
        self.assertIn('del "%~f0"', s)                               # self-delete

    def test_runs_from_temp_not_install_cwd(self):
        # the helper must NOT hold the install dir as its CWD or Windows blocks the
        # move/rmdir of that very directory; it cd's to %TEMP% first.
        s = update.windows_dir_swap_script(r"C:\app", r"C:\new", relaunch=True, pid=1)
        self.assertIn('cd /d "%TEMP%"', s)

    def test_polls_for_pid_capped_with_waitfor_only(self):
        # waits for OUR pid to exit (file-redirection poll, not a pipe), capped by a
        # counter so it can't hang. waitfor (not timeout/ping, which don't delay
        # window-less) supplies each per-iteration delay.
        s = update.windows_dir_swap_script(r"C:\app", r"C:\new", relaunch=True, pid=4321)
        self.assertIn('tasklist /FI "PID eq 4321"', s)
        self.assertIn('findstr /C:"4321"', s)
        self.assertIn("goto ccwait", s)                       # the poll loop
        self.assertIn("waitfor /t 1 ", s)                     # per-iteration delay
        # a failed/absent tasklist must NOT trigger an immediate swap-while-alive:
        # it's gated on errorlevel and keeps waiting (bounded by the cap).
        self.assertIn("if errorlevel 1 goto cctick", s)
        # timeout/ping don't delay in a console-less cmd, so they must not be relied on
        self.assertNotIn("timeout", s)
        self.assertNotIn("ping", s)

    def test_wait_s_is_the_iteration_cap(self):
        self.assertIn("if %_i% GEQ 7 ", update.windows_dir_swap_script(r"C:\a", r"C:\n", relaunch=False, pid=1, wait_s=7))
        self.assertIn("if %_i% GEQ 30 ", update.windows_dir_swap_script(r"C:\a", r"C:\n", relaunch=False, pid=1))  # default

    def test_rolls_back_if_copy_fails(self):
        # robocopy failure (errorlevel >= 8) or a missing exe restores the moved-aside
        # dir so the path is never left broken; relaunch only if an exe exists.
        s = update.windows_dir_swap_script(r"C:\app", r"C:\new", relaunch=True, pid=1)
        self.assertIn("if errorlevel 8 goto ccrollback", s)
        self.assertIn(r'move /Y "C:\app.old" "C:\app"', s)                       # restore old dir
        self.assertIn(r'if exist "C:\app\claude-continue.exe" start "" "C:\app\claude-continue.exe"', s)
        # success skips the rollback block by jumping to :ccok (NOT falling into it)
        self.assertIn(r'if exist "C:\app\claude-continue.exe" goto ccok', s)
        self.assertIn(":ccok", s)

    def test_falls_back_to_inplace_when_move_aside_fails(self):
        # if the move-aside didn't free the path (exe still present = the dir is held
        # open by another process), don't bail un-updated — route to the in-place
        # overwrite fallback. Pin: the guard sits between move-aside and the
        # rename-path robocopy, and jumps to :ccinplace.
        lines = update.windows_dir_swap_script(r"C:\app", r"C:\new", relaunch=False, pid=1).splitlines()
        move_aside = lines.index(r'move /Y "C:\app" "C:\app.old" >NUL 2>&1')
        guard = lines.index(r'if exist "C:\app\claude-continue.exe" goto ccinplace')
        robocopy = next(i for i, ln in enumerate(lines) if ln.startswith(r'robocopy "C:\new" "C:\app" /E /MOVE'))
        self.assertLess(move_aside, guard)   # guard follows the move-aside
        self.assertLess(guard, robocopy)     # and precedes the rename-path merge
        self.assertIn(":ccinplace", lines)

    def test_inplace_backs_up_before_overwriting(self):
        # the in-place fallback copies the held install to <dir>.old (backup) BEFORE
        # overwriting the new tree over it, so a partial overwrite can be restored.
        lines = update.windows_dir_swap_script(r"C:\app", r"C:\new", relaunch=False, pid=1).splitlines()
        tail = lines[lines.index(":ccinplace"):]
        backup = next(i for i, ln in enumerate(tail) if ln.startswith(r'robocopy "C:\app" "C:\app.old"'))
        overwrite = next(i for i, ln in enumerate(tail) if ln.startswith(r'robocopy "C:\new" "C:\app"'))
        self.assertLess(backup, overwrite)

    def test_inplace_aborts_overwrite_if_backup_fails(self):
        # if the backup robocopy fails (errorlevel >= 8) the in-place path must NOT
        # overwrite — relaunch the intact old install instead (no half-written tree).
        lines = update.windows_dir_swap_script(r"C:\app", r"C:\new", relaunch=False, pid=1).splitlines()
        tail = lines[lines.index(":ccinplace"):]
        first_guard = next(ln for ln in tail if ln.startswith("if errorlevel 8"))
        self.assertEqual(first_guard, "if errorlevel 8 goto ccrelaunch")

    def test_inplace_restores_old_files_on_overwrite_failure(self):
        # a failed overwrite restores the old files from the backup over the partial
        # tree, and refuses to relaunch a broken install.
        lines = update.windows_dir_swap_script(r"C:\app", r"C:\new", relaunch=False, pid=1).splitlines()
        self.assertIn("if errorlevel 8 goto ccinrestore", lines)
        rest = lines[lines.index(":ccinrestore"):]
        restore = next(i for i, ln in enumerate(rest) if ln.startswith(r'robocopy "C:\app.old" "C:\app"'))
        # the restore's OWN exit code must be checked (robocopy writes the root exe
        # before recursing, so an incomplete restore can leave the exe present yet the
        # tree mismatched) BEFORE the exe-presence guard — else a partial restore would
        # drop the backup and relaunch a bricked install.
        self.assertEqual(rest[restore + 1], "if errorlevel 8 goto ccend")
        self.assertEqual(rest[restore + 2], r'if not exist "C:\app\claude-continue.exe" goto ccend')

    def test_inplace_block_precedes_giveup(self):
        # the cap-give-up tail must stay swap-free (asserted elsewhere); the whole
        # in-place block therefore has to sit BEFORE :ccgiveup.
        lines = update.windows_dir_swap_script(r"C:\app", r"C:\new", relaunch=True, pid=1).splitlines()
        self.assertLess(lines.index(":ccinplace"), lines.index(":ccgiveup"))

    def test_rollback_never_nests_backup(self):
        # the restore `move` must be gated on the partial dir being cleared first —
        # otherwise Windows nests <dir>.old INSIDE the leftover dir, stranding the only
        # good copy. Pin: `if exist <dir> goto ccrelaunch` sits between the rollback
        # rmdir and the restore move.
        lines = update.windows_dir_swap_script(r"C:\app", r"C:\new", relaunch=False, pid=1).splitlines()
        rb_rmdir = lines.index(r'rmdir /S /Q "C:\app" >NUL 2>&1')
        guard = lines.index(r'if exist "C:\app" goto ccrelaunch')
        restore = lines.index(r'move /Y "C:\app.old" "C:\app" >NUL 2>&1')
        self.assertLess(rb_rmdir, guard)
        self.assertLess(guard, restore)

    def test_no_relaunch(self):
        s = update.windows_dir_swap_script(r"C:\a", r"C:\n", relaunch=False, pid=1)
        self.assertNotIn('start ""', s)

    def test_clears_and_cleans_old_backup(self):
        s = update.windows_dir_swap_script(r"C:\app", r"C:\new", relaunch=True, pid=1)
        # rmdir of <dir>.old appears three times: clear-stale before move-aside, the
        # rename-path backup drop on success/restore, and the in-place backup drop.
        self.assertEqual(s.count(r'rmdir /S /Q "C:\app.old"'), 3)

    def test_cap_gives_up_without_swap_or_relaunch(self):
        # when the wait cap expires with our PID STILL alive, jump to :ccgiveup and exit
        # — never swap (the running app locks its dir) or relaunch (spawn a 2nd instance).
        lines = update.windows_dir_swap_script(r"C:\app", r"C:\new", relaunch=True, pid=1, wait_s=5).splitlines()
        cap = next(i for i, ln in enumerate(lines) if ln.startswith("if %_i% GEQ 5 "))
        self.assertIn("goto ccgiveup", lines[cap])           # cap -> give up (not ccswap)
        self.assertLess(cap, lines.index(":ccswap"))         # the cap decision precedes the swap
        tail = "\n".join(lines[lines.index(":ccgiveup"):])   # the give-up path to EOF
        self.assertNotIn("robocopy", tail)
        self.assertNotIn("move /Y", tail)
        self.assertNotIn('start ""', tail)


@unittest.skipUnless(os.name == "nt", "exercises the real Windows swap .cmd via cmd.exe")
class TestWindowsDirSwapScriptLive(unittest.TestCase):
    """Run the actual generated .cmd against real temp dirs: the rename path on a free
    install dir, and the in-place fallback on a HELD-open one (a process whose CWD is
    the install dir blocks the rename exactly as an Explorer window or AV scan would).
    Validates the swap end-to-end, not just the script text."""

    def test_a_lock_that_cant_be_made_relaunches_one_held_does_not(self):
        # The generated mkdir line, run by cmd.exe: a lock that can't be made because
        # its folder refuses it starts the app again; one another helper holds doesn't.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        for case in ("refused", "held"):
            base = os.path.join(d, case)
            os.makedirs(base)
            if case == "refused":
                open(os.path.join(base, "parent"), "w").close()  # a file, not a folder
                install = os.path.join(base, "parent", "app")
            else:
                install = os.path.join(base, "app")
                os.makedirs(install + update._SWAP_LOCK_SUFFIX)
            script = update.windows_dir_swap_script(install, os.path.join(d, "new"), True,
                                                    pid=1)
            line = [ln for ln in script.split("\r\n") if ln.startswith("mkdir")][0]
            ended, relaunched = os.path.join(base, "ended"), os.path.join(base, "relaunched")
            sp = os.path.join(base, "t.cmd")
            with open(sp, "w") as f:
                f.write("\r\n".join(["@echo off", line, "goto :eof",
                                      ":ccend", 'echo x> "%s"' % ended, "goto :eof",
                                      ":ccrelaunch", 'echo x> "%s"' % relaunched, ""]))
            subprocess.run(["cmd", "/c", sp], cwd=base, timeout=60, stdin=subprocess.DEVNULL,
                           capture_output=True)
            self.assertEqual((os.path.exists(relaunched), os.path.exists(ended)),
                             (case == "refused", case == "held"), case)

    def test_a_refused_note_skips_the_swap_and_relaunches(self):
        # The real script, with two lines swapped out: its mkdir (the lock is made
        # beforehand, with a folder where the note goes, so the note can't be written)
        # and the relaunch's `start` (writes a marker instead of running anything).
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install, new = self._make_trees(d)
        lock = install + update._SWAP_LOCK_SUFFIX
        os.makedirs(os.path.join(lock, "owner"))
        relaunched = os.path.join(d, "relaunched")
        script = update.windows_dir_swap_script(install, new, relaunch=True, pid=999999,
                                                wait_s=5)
        lines = script.split("\r\n")
        made = [k for k, ln in enumerate(lines) if ln.startswith('mkdir "%s"' % lock)]
        start = [k for k, ln in enumerate(lines) if ' start "" ' in ln]
        self.assertEqual((len(made), len(start)), (1, 1))
        lines[made[0]] = "rem lock made by the test"
        # keep its exe check; only the launch becomes a marker
        cond, _, _ = lines[start[0]].partition(' start "" ')
        lines[start[0]] = '%s echo x> "%s"' % (cond, relaunched)
        sp = os.path.join(d, "swap.cmd")
        with open(sp, "w", newline="") as f:
            f.write("\r\n".join(lines))
        # stdin closed: the script's `del` of the note asks "Are you sure?" when a
        # folder sits there, and would otherwise wait on whatever stdin the suite has
        subprocess.run(["cmd", "/c", sp], cwd=d, timeout=90, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertTrue(os.path.exists(relaunched))
        self.assertEqual(self._read(install, "claude-continue.exe"), "OLD")
        self.assertFalse(os.path.exists(install + ".old"))

    def _make_trees(self, d):
        install = os.path.join(d, "app")
        os.makedirs(os.path.join(install, "_internal"))
        with open(os.path.join(install, "claude-continue.exe"), "w") as f:
            f.write("OLD")
        with open(os.path.join(install, "_internal", "lib.dll"), "w") as f:
            f.write("OLDDLL")
        with open(os.path.join(install, "ORPHAN.txt"), "w") as f:  # an old-only marker file
            f.write("orphan")
        new = os.path.join(d, "new", "claude-continue")
        os.makedirs(os.path.join(new, "_internal"))
        # The NEW contents MUST differ in SIZE from the OLD ones, as a real build
        # does. Equal-size pairs ("NEW"/"OLD") were the source of a long CI flake:
        # written microseconds apart, on a fast runner they could land on the same
        # mtime tick, and robocopy then classified the pair "Same" and SKIPPED the
        # in-place overwrite while still exiting success — 'OLD' != 'NEW', but only
        # when the ticks happened to collide. A size difference makes the class
        # "Changed", which robocopy always copies, deterministically. (The swap
        # script now also passes /IS /IT, closing the same-size skip for real; the
        # "Modified" class — same size+mtime, differing NTFS change time — is only
        # coverable with /IM, which older Windows robocopy lacks, so the updater
        # doesn't use it and this test doesn't manufacture that state.)
        with open(os.path.join(new, "claude-continue.exe"), "w") as f:
            f.write("NEW-V2")
        with open(os.path.join(new, "_internal", "lib.dll"), "w") as f:
            f.write("NEWDLL-V2")
        return install, new

    def _run_script(self, d, install, new, env=None):
        # pid 999999 doesn't exist -> tasklist reports no match -> the wait loop falls
        # straight through to the swap (verified: tasklist returns errorlevel 0 here).
        script = update.windows_dir_swap_script(install, new, relaunch=False, pid=999999, wait_s=5)
        # From a folder cmd used to split, launched as the app launches it: the
        # script's own %~f0 / %~dp0 must hold too.
        folder = os.path.join(d, "John (Work) @x!")
        os.makedirs(folder, exist_ok=True)
        sp = os.path.join(folder, "swap.cmd")
        with open(sp, "w", newline="") as f:
            f.write(script)
        subprocess.run(update.cmd_script_command(sp), cwd=tempfile.gettempdir(), timeout=90,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       env=None if env is None else dict(os.environ, **env))
        # Every path of the script ends by deleting itself and its folder: gone, the
        # script ran to its end and its own %~f0 and %~dp0 held under that name.
        self.assertFalse(os.path.exists(folder), "the swap script did not reach its end")

    def _read(self, *parts):
        with open(os.path.join(*parts)) as f:
            return f.read()

    def _hold_dir(self, install):
        # Hold the install dir open the way Explorer / an AV scan does — as a live
        # process's CURRENT DIRECTORY. That blocks renaming the dir but adds NO
        # unreadable file inside it, so the in-place backup robocopy can still copy the
        # tree (an open file handle inside the dir can fail that backup under some
        # Python file-share modes). The child prints "R" once its CWD is set, so the
        # lock is established before we proceed (no startup race); killed on cleanup.
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import os,sys,time; os.chdir(sys.argv[1]); sys.stdout.write('R'); "
             "sys.stdout.flush(); time.sleep(120)", install],
            stdout=subprocess.PIPE)

        def _stop():
            holder.kill()
            try:
                holder.wait(timeout=5)
            except Exception:
                pass

        self.addCleanup(_stop)
        holder.stdout.read(1)  # block until the CWD lock is established
        return holder

    def test_a_failed_restore_keeps_the_backup_and_no_stale_marker_vouches_for_it(self):
        # The new tree lands without its exe, so the script rolls back; the backup is
        # held (as a process's current directory), so moving it back fails. It is then
        # the only copy: it must survive, and no ".done" marker may say it is safe to
        # drop — not even one an earlier update left behind.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install, new = self._make_trees(d)
        os.remove(os.path.join(new, "claude-continue.exe"))
        old = install + ".old"
        done = old + update._OLD_DONE_SUFFIX
        with open(done, "w") as f:
            f.write("ok")  # left by an earlier, successful update
        script = update.windows_dir_swap_script(install, new, relaunch=False, pid=999999,
                                                wait_s=5)
        lines = script.split("\r\n")
        # Hold <install>.old the moment it exists: run the script up to the move-aside,
        # hold, then run the rest. Splitting at the robocopy line keeps the order real.
        cut = next(i for i, line in enumerate(lines) if line.startswith("robocopy"))
        first = os.path.join(d, "first.cmd")
        rest = os.path.join(d, "rest.cmd")
        with open(first, "w", newline="") as f:
            f.write("\r\n".join(lines[:cut] + ["exit /b 0"]) + "\r\n")
        with open(rest, "w", newline="") as f:
            f.write("\r\n".join(["@echo off"] + lines[cut:]) + "\r\n")
        run = dict(cwd=tempfile.gettempdir(), timeout=90, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)
        subprocess.run(["cmd", "/c", first], **run)
        self.assertTrue(os.path.isdir(old))
        self.assertFalse(os.path.exists(done))  # the stale marker went first
        holder = self._hold_dir(old)
        subprocess.run(["cmd", "/c", rest], **run)
        holder.kill()
        holder.wait(timeout=5)
        self.assertEqual(self._read(old, "claude-continue.exe"), "OLD")
        self.assertEqual(self._read(old, "_internal", "lib.dll"), "OLDDLL")
        self.assertFalse(os.path.exists(done))

    def test_a_second_swap_of_the_same_install_does_nothing(self):
        # Two app windows both updating: the second helper would clear the backup
        # the first had just made. It finds the first one's lock and leaves.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install, new = self._make_trees(d)
        lock = install + update._SWAP_LOCK_SUFFIX
        os.mkdir(lock)  # the first helper is mid-swap
        self._run_script(d, install, new)
        self.assertEqual(self._read(install, "claude-continue.exe"), "OLD")
        self.assertFalse(os.path.exists(install + ".old"))
        self.assertTrue(os.path.isdir(lock))  # not its lock to remove

    def test_an_inherited_lock_flag_does_not_make_the_lock_ours(self):
        # The app a helper relaunches inherits _cclock=1, and so does the helper of
        # its next update: finding the lock taken, it must not remove it.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install, new = self._make_trees(d)
        lock = install + update._SWAP_LOCK_SUFFIX
        os.mkdir(lock)
        self._run_script(d, install, new, env={"_cclock": "1"})
        self.assertTrue(os.path.isdir(lock))
        self.assertEqual(self._read(install, "claude-continue.exe"), "OLD")

    def test_the_swap_stops_if_its_note_cant_be_written(self):
        lines = update.windows_dir_swap_script(r"C:\app", r"C:\new", True, pid=1).split("\r\n")
        note = [i for i, ln in enumerate(lines) if "\\owner\")" in ln and ln.startswith("(echo")]
        self.assertEqual(len(note), 1)
        self.assertTrue(lines[note[0]].endswith("|| goto ccrelaunch"))
        swap = [i for i, ln in enumerate(lines) if ln.startswith('move /Y "C:\\app" ')]
        self.assertTrue(swap and note[0] < swap[0], swap)

    def test_a_backup_that_will_not_go_stops_the_swap(self):
        # A file in the old backup held open: rmdir leaves the folder, and `move`
        # put the live install inside it, where the next cleanup deleted it.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install, new = self._make_trees(d)
        old = install + ".old"
        os.makedirs(old)
        open(old + update._OLD_DONE_SUFFIX, "w").close()
        held = open(os.path.join(old, "held.dll"), "w")
        self.addCleanup(held.close)
        self._run_script(d, install, new)
        self.assertEqual(self._read(install, "claude-continue.exe"), "OLD")  # untouched
        self.assertFalse(os.path.exists(os.path.join(old, "app")))           # not moved in
        # the remnant keeps its marker: the next launch finishes removing it rather
        # than offering it as "the previous version"
        self.assertTrue(os.path.exists(old + update._OLD_DONE_SUFFIX))

    def test_a_helper_removes_its_private_folder_with_itself(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        folder = os.path.join(d, "cc-helper-x")
        os.makedirs(folder)
        sp = os.path.join(folder, "h.cmd")
        with open(sp, "w", newline="") as f:
            f.write("@echo off\r\n" + update._DELETE_SELF_AND_FOLDER + "\r\n")
        subprocess.run(["cmd", "/c", sp], cwd=d, timeout=60, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertFalse(os.path.exists(folder))

    def test_a_swap_removes_its_own_lock(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install, new = self._make_trees(d)
        self._run_script(d, install, new)
        self.assertEqual(self._read(install, "claude-continue.exe"), "NEW-V2")
        self.assertFalse(os.path.exists(install + update._SWAP_LOCK_SUFFIX))

    def test_rename_path_swaps_a_free_install(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        install, new = self._make_trees(d)
        self._run_script(d, install, new)
        self.assertEqual(self._read(install, "claude-continue.exe"), "NEW-V2")       # new tree landed
        self.assertEqual(self._read(install, "_internal", "lib.dll"), "NEWDLL-V2")
        # clean replace (atomic rename + robocopy /MOVE): the old-only orphan is gone,
        # and the .old backup was dropped.
        self.assertFalse(os.path.exists(os.path.join(install, "ORPHAN.txt")))
        self.assertFalse(os.path.exists(install + ".old"))

    def test_inplace_path_swaps_a_held_install(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        install, new = self._make_trees(d)
        self._hold_dir(install)  # dir held open -> move-aside fails -> in-place path
        # sanity: the hold really does block the rename, else we'd silently be
        # re-testing the rename path.
        with self.assertRaises(OSError):
            os.rename(install, install + ".probe")
        self._run_script(d, install, new)
        self.assertEqual(self._read(install, "claude-continue.exe"), "NEW-V2")       # overwrote despite the lock
        self.assertEqual(self._read(install, "_internal", "lib.dll"), "NEWDLL-V2")
        # the in-place overwrite does NOT purge, so the old-only orphan survives —
        # which also proves the in-place path ran (rename would have dropped it).
        self.assertTrue(os.path.exists(os.path.join(install, "ORPHAN.txt")))

    def test_inplace_restores_old_install_when_overwrite_fails(self):
        # drive the in-place path (held dir), then force the OVERWRITE robocopy to fail
        # deterministically by pointing its source at a non-existent tree (robocopy
        # exit 16). The script must back up, fail the overwrite, restore the old files
        # from the backup, and leave the original install intact — never a half-tree.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        install, _ = self._make_trees(d)
        bad_new = os.path.join(d, "missing", "claude-continue")  # source doesn't exist -> robocopy 16
        self._hold_dir(install)
        with self.assertRaises(OSError):
            os.rename(install, install + ".probe")          # confirm the dir is held
        self._run_script(d, install, bad_new)
        # overwrite failed -> restore ran -> the old install is intact (not bricked).
        self.assertEqual(self._read(install, "claude-continue.exe"), "OLD")
        self.assertEqual(self._read(install, "_internal", "lib.dll"), "OLDDLL")


def _make_onedir_zip(d, *, with_exe=True):
    """A minimal one-dir release zip: top-level claude-continue/ (+ exe + _internal)."""
    src = os.path.join(d, "tree", "claude-continue")
    os.makedirs(os.path.join(src, "_internal"))
    if with_exe:
        with open(os.path.join(src, "claude-continue.exe"), "w") as f:
            f.write("newexe")
    with open(os.path.join(src, "_internal", "python311.dll"), "w") as f:
        f.write("dll")
    zip_path = os.path.join(d, "update.zip")
    root = os.path.join(d, "tree")
    with zipfile.ZipFile(zip_path, "w") as zf:
        for base, _, files in os.walk(root):
            for fn in files:
                full = os.path.join(base, fn)
                zf.write(full, os.path.relpath(full, root))
    return zip_path


class TestApplyWindowsDir(unittest.TestCase):
    def _install(self, d):
        install = os.path.join(d, "install")
        os.makedirs(install)
        exe = os.path.join(install, "claude-continue.exe")
        open(exe, "w").close()
        return install, exe

    def test_launches_helper_with_no_window_kwargs(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        _, exe = self._install(d)
        zip_path = _make_onedir_zip(d)
        tmp = os.path.join(d, "work")
        os.makedirs(tmp)
        with mock.patch("claude_continue.update.osenv.no_window_kwargs", return_value={"creationflags": 0x08000000}) as nwk, \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update._allow_foreground_handoff"), \
             mock.patch("claude_continue.update.subprocess.Popen") as popen:
            update._apply_windows_dir(zip_path, tmp, relaunch=True)
        nwk.assert_called()                                 # CREATE_NO_WINDOW, not DETACHED
        argv, kwargs = popen.call_args
        self.assertTrue(argv[0].startswith('cmd /d /v:off /s /c ""'))  # cmd /c <script>
        self.assertEqual(kwargs.get("creationflags"), 0x08000000)
        # the helper must run from %TEMP%, NOT the install dir, or Windows blocks the
        # move/rmdir of that very directory (it would be a live process's CWD).
        self.assertEqual(kwargs.get("cwd"), tempfile.gettempdir())
        with open(_script_of(argv[0]), "rb") as f:                   # binary: see the real bytes
            raw = f.read()
        self.assertIn(b"robocopy", raw)                     # the real dir-swap script was written
        self.assertIn(b'cd /d "%TEMP%"', raw)               # belt-and-suspenders CWD escape
        self.assertIn(b"\r\n", raw)                         # CRLF preserved (newline="")
        self.assertNotIn(b"\r\r\n", raw)                    # not doubled
        # the zip was extracted and validated before anything was spawned
        self.assertTrue(os.path.isfile(os.path.join(tmp, "extracted", "claude-continue", "claude-continue.exe")))

    def test_writes_pending_stamp_with_target_version(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        _, exe = self._install(d)
        zip_path = _make_onedir_zip(d)
        tmp = os.path.join(d, "work")
        os.makedirs(tmp)
        with mock.patch("claude_continue.update.osenv.no_window_kwargs", return_value={}), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update._allow_foreground_handoff"), \
             mock.patch("claude_continue.update.subprocess.Popen"):
            update._apply_windows_dir(zip_path, tmp, relaunch=True, target_version="v0.7.0")
        with open(exe + update._PENDING_SUFFIX) as f:
            self.assertEqual(f.read().strip(), "v0.7.0")

    def test_no_pending_stamp_when_helper_spawn_fails(self):
        # the stamp is written only AFTER the helper spawns; a failed spawn must leave
        # NO stamp (else cleanup_stale_update shows a false "didn't complete" warning
        # even though the running install was never touched).
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        _, exe = self._install(d)
        zip_path = _make_onedir_zip(d)
        tmp = os.path.join(d, "work")
        os.makedirs(tmp)
        with mock.patch("claude_continue.update.osenv.no_window_kwargs", return_value={}), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.subprocess.Popen", side_effect=OSError("nope")):
            with self.assertRaises(update.UpdateError):
                update._apply_windows_dir(zip_path, tmp, relaunch=True, target_version="v9.9.9")
        self.assertFalse(os.path.exists(exe + update._PENDING_SUFFIX))

    def test_refuses_path_with_percent(self):
        # a '%' in the install folder triggers cmd var-expansion and would corrupt the
        # script -> fail cleanly via the path guard. Use a VALID zip so the ONLY thing
        # that can raise is the guard (a missing/bad zip would also raise UpdateError,
        # masking a regression that dropped the guard).
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "50%done")
        os.makedirs(install)
        exe = os.path.join(install, "claude-continue.exe")
        open(exe, "w").close()
        zip_path = _make_onedir_zip(d)
        tmp = os.path.join(d, "work")
        os.makedirs(tmp)
        with mock.patch("claude_continue.update.sys.executable", exe):
            with self.assertRaisesRegex(update.UpdateError, r"app folder|characters that would break"):
                update._apply_windows_dir(zip_path, tmp, relaunch=False)

    def test_rejects_zip_without_exe(self):
        # an archive that has claude-continue/ but no exe inside must be refused
        # before any swap is attempted.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        _, exe = self._install(d)
        zip_path = _make_onedir_zip(d, with_exe=False)
        tmp = os.path.join(d, "work")
        os.makedirs(tmp)
        with mock.patch("claude_continue.update.osenv.detect", return_value="windows"), \
             mock.patch("claude_continue.update.sys.executable", exe):
            with self.assertRaises(update.UpdateError):
                update._apply_windows_dir(zip_path, tmp, relaunch=False)


class TestSafeExtract(unittest.TestCase):
    def _zip_with(self, d, arcname):
        zp = os.path.join(d, "evil.zip")
        with zipfile.ZipFile(zp, "w") as zf:
            zf.writestr(arcname, "x")
        return zp

    def test_rejects_parent_traversal(self):
        # a member that escapes the target via ../ must be refused before extraction
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        dest = os.path.join(d, "dest")
        os.makedirs(dest)
        zp = self._zip_with(d, "../escape.txt")
        with zipfile.ZipFile(zp) as zf:
            with self.assertRaises(update.UpdateError):
                update._safe_extract(zf, dest)
        self.assertFalse(os.path.exists(os.path.join(d, "escape.txt")))  # nothing written outside dest

    def test_rejects_deeper_traversal(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        dest = os.path.join(d, "dest")
        os.makedirs(dest)
        zp = self._zip_with(d, "../../escape.txt")
        with zipfile.ZipFile(zp) as zf:
            with self.assertRaises(update.UpdateError):
                update._safe_extract(zf, dest)

    def test_allows_normal_nested_member(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        dest = os.path.join(d, "dest")
        os.makedirs(dest)
        zp = self._zip_with(d, "claude-continue/_internal/python311.dll")
        with zipfile.ZipFile(zp) as zf:
            update._safe_extract(zf, dest)  # no raise
        self.assertTrue(os.path.isfile(os.path.join(dest, "claude-continue", "_internal", "python311.dll")))


class TestPrivateHelperScripts(unittest.TestCase):
    """Helper scripts used fixed names in the shared temp folder: two instances
    overwrote each other's script while cmd.exe was still reading it, and on a shared
    /tmp another account could plant the file first."""

    def test_each_script_gets_its_own_folder(self):
        a = update.private_script_path("claude-continue-update.cmd")
        b = update.private_script_path("claude-continue-update.cmd")
        self.assertNotEqual(os.path.dirname(a), os.path.dirname(b))
        for p in (a, b):
            self.assertTrue(os.path.basename(os.path.dirname(p)).startswith(update._HELPER_PREFIX))
            self.assertEqual(os.path.dirname(os.path.dirname(p)), tempfile.gettempdir())

    def test_wait_files_live_beside_the_script_not_in_shared_temp(self):
        from claude_continue import selfremove
        for script in (update.windows_dir_swap_script(r"C:\app", r"C:\new", True, pid=1),
                       selfremove.windows_self_delete_script(r"C:\app", pid=1)):
            self.assertNotIn("%TEMP%\\cc-", script)
            self.assertIn("%~dp0cc-", script)

    def test_spawned_update_helper_is_not_at_the_old_fixed_path(self):
        # The update itself, end to end up to the spawn: each launch gets a script
        # in a private folder of its own.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "app")
        os.makedirs(install)
        exe = os.path.join(install, "claude-continue.exe")
        open(exe, "w").close()
        zp = os.path.join(d, "release.zip")
        with zipfile.ZipFile(zp, "w") as zf:
            zf.writestr("claude-continue/claude-continue.exe", "NEW")
        scripts = []
        with mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch.object(update, "assert_app_only_folder"), \
             mock.patch.object(update.osenv, "no_window_kwargs", return_value={}), \
             mock.patch("claude_continue.update.subprocess.Popen") as popen:
            for run in ("one", "two"):
                tmp = os.path.join(d, run)
                os.makedirs(tmp)
                update._apply_windows_dir(zp, tmp, relaunch=False)
                scripts.append(_script_of(popen.call_args[0][0]))
        self.assertNotEqual(scripts[0], scripts[1])
        for s in scripts:
            self.assertTrue(os.path.isfile(s))
            self.assertNotEqual(os.path.dirname(s), tempfile.gettempdir())

    def test_spawned_remove_helper_is_not_at_the_old_fixed_path(self):
        from claude_continue import selfremove
        with mock.patch.object(selfremove.osenv, "is_macos", return_value=False), \
             mock.patch.object(selfremove.osenv, "no_window_kwargs", return_value={}), \
             mock.patch.object(update, "assert_app_only_folder"), \
             mock.patch("claude_continue.selfremove.subprocess.Popen") as popen:
            selfremove._spawn_self_delete(r"C:\app")
            selfremove._spawn_self_delete(r"C:\app")
        first, second = (_script_of(c[0][0]) for c in popen.call_args_list)
        self.assertNotEqual(first, second)
        self.assertNotEqual(os.path.dirname(first), tempfile.gettempdir())

    def test_a_folder_that_only_shares_the_name_keeps_its_contents(self):
        isolated = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, isolated, True)
        theirs = os.path.join(isolated, update._HELPER_PREFIX + "project")
        os.mkdir(theirs)
        for name in ("notes.txt", "claude-continue-update.cmd"):
            open(os.path.join(theirs, name), "w").close()
        os.utime(theirs, (0, 0))
        exe = os.path.join(isolated, "claude-continue.exe")
        open(exe, "w").close()
        with mock.patch("claude_continue.update.tempfile.gettempdir", return_value=isolated), \
             mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            update.cleanup_stale_update()
        self.assertEqual(sorted(os.listdir(theirs)), ["claude-continue-update.cmd", "notes.txt"])

    def test_the_swap_clears_an_earlier_marker_before_touching_the_backup(self):
        lines = update.windows_dir_swap_script(r"C:\app", r"C:\new", True, pid=1).split("\r\n")
        done = "C:\\app.old" + update._OLD_DONE_SUFFIX
        clear = lines.index('del "%s" >NUL 2>&1' % done)
        self.assertEqual(lines[clear + 1], 'if exist "%s" goto ccrelaunch' % done)
        # a new swap's failure gets its own warning
        self.assertEqual(lines[clear + 2], 'del "C:\\app.old%s" >NUL 2>&1' % update._OLD_TOLD_SUFFIX)
        # cleared before the move makes the new backup, after the old one is gone (a
        # remnant keeps its marker, so the next launch finishes removing it)
        drop = lines.index('rmdir /S /Q "C:\\app.old" >NUL 2>&1')
        self.assertEqual(lines[drop + 1], 'if exist "C:\\app.old" goto ccrelaunch')
        self.assertLess(drop, clear)
        self.assertLess(clear, lines.index('move /Y "C:\\app" "C:\\app.old" >NUL 2>&1'))
        # and a rollback never falls through into the backup removal
        restore = lines.index('move /Y "C:\\app.old" "C:\\app" >NUL 2>&1')
        self.assertEqual(lines[restore + 1], "goto ccrelaunch")

    @unittest.skipUnless(os.name == "nt", "a directory junction is a Windows thing")
    def test_a_junction_named_like_a_helper_folder_is_not_followed(self):
        isolated = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, isolated, True)
        elsewhere = os.path.join(isolated, "elsewhere")
        os.mkdir(elsewhere)
        open(os.path.join(elsewhere, "claude-continue-update.cmd"), "w").close()
        link = os.path.join(isolated, update._HELPER_PREFIX + "abc")
        import _winapi
        _winapi.CreateJunction(elsewhere, link)
        self.addCleanup(lambda: os.path.isdir(link) and os.rmdir(link))
        self.assertFalse(update.remove_helper_folder(link))
        self.assertTrue(os.path.isfile(os.path.join(elsewhere, "claude-continue-update.cmd")))

    def test_reaps_old_helper_folders_with_the_update_leftovers(self):
        isolated = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, isolated, True)
        helper = os.path.join(isolated, update._HELPER_PREFIX + "abc")
        os.mkdir(helper)
        for name in ("claude-continue-update.cmd", "cc-update-wait.txt"):
            open(os.path.join(helper, name), "w").close()
        os.utime(helper, (0, 0))
        exe = os.path.join(isolated, "claude-continue.exe")
        open(exe, "w").close()
        with mock.patch("claude_continue.update.tempfile.gettempdir", return_value=isolated), \
             mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            update.cleanup_stale_update()
        self.assertFalse(os.path.exists(helper))


class TestUpdateMovesOnlyTheAppsOwnFolder(unittest.TestCase):
    def test_foreign_entries_names_what_is_not_ours(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        for name in ("claude-continue.exe", "claude-continue.exe" + update._PENDING_SUFFIX,
                     "report.docx"):
            open(os.path.join(d, name), "w").close()
        os.mkdir(os.path.join(d, "_internal"))
        os.mkdir(os.path.join(d, "photos"))
        self.assertEqual(update.foreign_entries(d), ["photos", "report.docx"])

    def test_apply_refuses_before_touching_a_shared_folder(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "Downloads")
        os.makedirs(os.path.join(install, "_internal"))
        exe = os.path.join(install, "claude-continue.exe")
        open(exe, "w").close()
        open(os.path.join(install, "tax-return.pdf"), "w").close()
        with mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.subprocess.Popen") as popen:
            with self.assertRaises(update.UpdateError) as caught:
                update._apply_windows_dir(os.path.join(d, "none.zip"), d, True, "9.9.9")
        self.assertIn("tax-return.pdf", str(caught.exception))
        popen.assert_not_called()

    def test_apply_refuses_while_another_swap_is_under_way(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "app")
        os.makedirs(os.path.join(install, "_internal"))
        exe = os.path.join(install, "claude-continue.exe")
        open(exe, "w").close()
        os.mkdir(os.path.realpath(install) + update._SWAP_LOCK_SUFFIX)
        with mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.subprocess.Popen") as popen:
            with self.assertRaises(update.UpdateError) as caught:
                update._apply_windows_dir(os.path.join(d, "none.zip"), d, True, "9.9.9")
        self.assertIn("in progress", str(caught.exception))
        popen.assert_not_called()

    def _lock_with(self, install, owner, age_s):
        lock = install + update._SWAP_LOCK_SUFFIX
        os.mkdir(lock)
        if owner is not None:
            with open(os.path.join(lock, "owner"), "w") as f:
                f.write(owner + "\n")
        old = time.time() - age_s
        os.utime(lock, (old, old))
        return lock

    def _refusal(self, install):
        with self.assertRaises(update.UpdateError) as caught:
            update.assert_no_unresolved_backup(install)
        return str(caught.exception)

    def test_a_lock_is_never_removed_only_explained(self):
        # Every automatic removal tried could race a helper taking the lock, and two
        # swaps at once can clear the backup: Update says whose it is instead.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        cases = (("ours-old", update._SWAP_LOCK_OWNER, 7200, "didn't finish"),
                 ("empty-old", None, 7200, "didn't finish"),
                 ("ours-new", update._SWAP_LOCK_OWNER, 10, "in progress"),
                 ("empty-new", None, 10, "in progress"),
                 ("theirs", "someone's notes", 7200, "isn't one this app left"))
        for name, owner, age, says in cases:
            install = os.path.join(d, name)
            lock = self._lock_with(install, owner, age)
            self.assertIn(says, self._refusal(install), name)
            self.assertTrue(os.path.isdir(lock), name)
            self.assertEqual(os.path.exists(os.path.join(lock, "owner")), owner is not None, name)

    def test_a_huge_note_is_not_read_whole(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "app")
        lock = self._lock_with(install, update._SWAP_LOCK_OWNER + "x" * 100000, 7200)
        reads = []
        real_open = open

        def spy(path, *a, **k):
            f = real_open(path, *a, **k)
            real_read = f.read
            f.read = lambda n=-1: reads.append(n) or real_read(n)
            return f

        with mock.patch("builtins.open", spy):
            self.assertFalse(update.swap_lock_left_by_us(lock))
        self.assertTrue(reads and all(0 < n < 100 for n in reads), reads)

    def test_a_lock_gone_while_being_looked_at_lets_the_update_go_on(self):
        # its helper finished just then: not "a stranger's folder in the way"
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "app")
        lock = self._lock_with(install, update._SWAP_LOCK_OWNER, 10)

        def finished(path):
            shutil.rmtree(path)
            return False

        with mock.patch("claude_continue.update.swap_lock_left_by_us", finished):
            update.assert_no_unresolved_backup(install)
        self.assertFalse(os.path.exists(lock))

    def test_in_progress_names_the_lock_and_when_it_counts_as_stopped(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "app")
        lock = self._lock_with(install, None, 10)
        said = self._refusal(install)
        self.assertIn(lock, said)
        stale_at = os.path.getmtime(lock) + update._SWAP_LOCK_STALE_S
        self.assertIn("after %s it counts as stopped"
                      % time.strftime("%H:%M", time.localtime(stale_at)), said)

    def test_a_note_that_only_starts_like_ours_is_not_ours(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        lock = self._lock_with(os.path.join(d, "app"),
                               update._SWAP_LOCK_OWNER + " " * 8 + "my notes", 7200)
        self.assertFalse(update.swap_lock_left_by_us(lock))

    def test_a_lock_dated_up_to_five_minutes_ahead_is_still_in_progress(self):
        # Pinned in seconds, not from the constant: 300 ahead is fresh, 301 isn't.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "app")
        lock = self._lock_with(install, None, 0)
        stamp = os.path.getmtime(lock)
        for ahead, says in ((300, "in progress"), (301, "didn't finish")):
            with mock.patch("claude_continue.update.time.time", return_value=stamp - ahead):
                self.assertIn(says, self._refusal(install), ahead)

    def test_a_lock_dated_in_the_future_is_one_that_did_not_finish(self):
        # it would otherwise read as in progress until that date
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "app")
        self._lock_with(install, None, -30 * 86400)
        self.assertIn("didn't finish", self._refusal(install))

    def test_a_lock_dated_out_of_range_still_gets_a_message(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "app")
        self._lock_with(install, None, 10)
        with mock.patch("claude_continue.update.time.localtime",
                        side_effect=OverflowError("out of range")):
            self.assertIn("an hour after it was made", self._refusal(install))

    def test_a_file_in_the_way_is_not_ours(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "app")
        with open(install + update._SWAP_LOCK_SUFFIX, "w") as f:
            f.write("x")
        self.assertIn("isn't one this app left", self._refusal(install))

    def test_a_launch_leaves_a_stale_lock_alone(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "app")
        os.makedirs(install)
        exe = os.path.join(install, "claude-continue.exe")
        open(exe, "w").close()
        lock = self._lock_with(install, update._SWAP_LOCK_OWNER, 7200)
        with mock.patch("claude_continue.update.tempfile.gettempdir", return_value=d), \
             mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            update.cleanup_stale_update()
        self.assertTrue(os.path.isfile(os.path.join(lock, "owner")))

    def test_apply_refuses_while_an_earlier_backup_is_kept(self):
        # The swap clears <install>.old to make room; one with no completion marker
        # may be the only intact copy, and retrying Update would have deleted it.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "app")
        os.makedirs(os.path.join(install, "_internal"))
        exe = os.path.join(install, "claude-continue.exe")
        open(exe, "w").close()
        os.makedirs(os.path.join(install + ".old", "_internal"))
        with mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.subprocess.Popen") as popen:
            with self.assertRaises(update.UpdateError) as caught:
                update._apply_windows_dir(os.path.join(d, "none.zip"), d, True, "9.9.9")
        self.assertIn(os.path.realpath(install) + ".old", str(caught.exception))
        popen.assert_not_called()
        self.assertTrue(os.path.isdir(os.path.join(install + ".old", "_internal")))

    def test_the_swap_script_never_clears_an_unmarked_backup(self):
        lines = update.windows_dir_swap_script(r"C:\app", r"C:\new", True, pid=1).split("\r\n")
        guard = lines.index('if exist "C:\\app.old" if not exist "C:\\app.old%s" goto ccrelaunch'
                            % update._OLD_DONE_SUFFIX)
        self.assertLess(guard, lines.index('rmdir /S /Q "C:\\app.old" >NUL 2>&1'))
        self.assertLess(guard, lines.index('del "C:\\app.old%s" >NUL 2>&1' % update._OLD_DONE_SUFFIX))


class TestCleanupStaleUpdate(unittest.TestCase):
    def test_removes_old_dir_when_frozen_on_windows(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "install")
        os.makedirs(install)
        exe = os.path.join(install, "claude-continue.exe")
        open(exe, "w").close()
        old = install + ".old"            # the swap leaves a <install>.old DIRECTORY
        os.makedirs(old)
        open(os.path.join(old, "marker"), "w").close()
        open(old + update._OLD_DONE_SUFFIX, "w").close()  # the swap finished cleanly
        with mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            update.cleanup_stale_update()
        self.assertFalse(os.path.exists(old))  # leftover dir removed
        self.assertFalse(os.path.exists(old + update._OLD_DONE_SUFFIX))  # and its marker
        self.assertTrue(os.path.exists(exe))   # the live exe untouched

    def _cleanup_frozen(self, exe):
        with mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            return update.cleanup_stale_update()

    def _marked_backup(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "install")
        os.makedirs(install)
        exe = os.path.join(install, "claude-continue.exe")
        open(exe, "w").close()
        old = install + ".old"
        os.makedirs(old)
        open(old + update._OLD_DONE_SUFFIX, "w").close()
        return install, exe, old

    def test_a_marked_backup_is_kept_while_a_swap_holds_the_lock(self):
        # The swap under way may have just made that very path its new backup.
        install, exe, old = self._marked_backup()
        os.mkdir(install + update._SWAP_LOCK_SUFFIX)
        self._cleanup_frozen(exe)
        self.assertTrue(os.path.isdir(old))
        self.assertTrue(os.path.isdir(install + update._SWAP_LOCK_SUFFIX))  # not ours

    def test_a_note_that_cannot_be_written_leaves_no_lock(self):
        # mkdir took the lock, the owner note failed (disk full): an empty .swap
        # left behind would refuse every Update.
        install, exe, old = self._marked_backup()
        with mock.patch("claude_continue.update.open", side_effect=OSError("full"),
                        create=True):
            self._cleanup_frozen(exe)
        self.assertFalse(os.path.exists(install + update._SWAP_LOCK_SUFFIX))
        self.assertTrue(os.path.isdir(old))  # not removed without the lock's note

    def test_reaping_a_backup_leaves_no_lock_behind(self):
        install, exe, old = self._marked_backup()
        self._cleanup_frozen(exe)
        self.assertFalse(os.path.exists(old))
        self.assertFalse(os.path.exists(install + update._SWAP_LOCK_SUFFIX))

    def test_keeps_old_dir_without_the_done_marker(self):
        # A robocopy that failed partway leaves the new exe without its _internal folder
        # and relaunches it; <install>.old is then the only intact copy. An exe at the
        # path is not proof of a complete install, so nothing may reap the backup here.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "install")
        os.makedirs(install)
        exe = os.path.join(install, "claude-continue.exe")
        open(exe, "w").close()
        old = install + ".old"
        os.makedirs(os.path.join(old, "_internal"))
        with mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            warn = update.cleanup_stale_update()
            again = update.cleanup_stale_update()
        self.assertTrue(os.path.isdir(os.path.join(old, "_internal")))
        self.assertIn(os.path.realpath(old), warn)
        # Said once: a backup an older build's swap left (it wrote no marker) is kept
        # for good, and a warning at every launch would help no one.
        self.assertIsNone(again)
        self.assertTrue(os.path.isdir(os.path.join(old, "_internal")))

    def test_swap_script_marks_the_backup_safe_only_after_a_complete_install(self):
        s = update.windows_dir_swap_script(r"C:\app", r"C:\new", True, pid=1)
        lines = s.split("\r\n")
        marker = 'echo ok> "C:\\app.old%s"' % update._OLD_DONE_SUFFIX
        self.assertEqual(lines.count(marker), 2)
        for label in (":ccok", ":ccindone"):
            at = lines.index(label)
            self.assertEqual(lines[at + 1], marker)  # written before the backup is dropped
            self.assertEqual(lines[at + 2], 'rmdir /S /Q "C:\\app.old" >NUL 2>&1')
        # never on the failure paths: the rollback that cannot clear a partial tree
        # jumps past :ccok, and a failed in-place restore ends at :ccend.
        self.assertLess(lines.index('if exist "C:\\app" goto ccrelaunch'), lines.index(":ccok"))

    def test_a_failed_update_and_a_kept_backup_are_both_reported(self):
        # The kept-backup note is shown once; the failed-update note used to replace
        # it, and the way back was never shown.
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "install")
        os.makedirs(install)
        exe = os.path.join(install, "claude-continue.exe")
        open(exe, "w").close()
        os.makedirs(os.path.join(install + ".old", "_internal"))
        with open(exe + update._PENDING_SUFFIX, "w") as f:
            f.write("9.9.9")
        with mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.__version__", "0.6.1"), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            warn = update.cleanup_stale_update()
        self.assertIn("9.9.9", warn)
        self.assertIn(os.path.realpath(install) + ".old", warn)

    def test_pending_stamp_warns_when_version_did_not_advance(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        exe = os.path.join(d, "claude-continue.exe")
        open(exe, "w").close()
        pending = exe + update._PENDING_SUFFIX
        with open(pending, "w") as f:
            f.write("9.9.9")  # we tried to install 9.9.9 but we're still on the old build
        with mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.__version__", "0.6.1"), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            warn = update.cleanup_stale_update()
        self.assertIsNotNone(warn)
        self.assertIn("9.9.9", warn)
        self.assertIn("check that %s can be written to" % os.path.dirname(os.path.realpath(d)),
                      warn)  # where the lock goes; a retry alone may keep failing
        self.assertFalse(os.path.exists(pending))  # cleared so it warns at most once

    def test_pending_stamp_silent_when_version_advanced(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        exe = os.path.join(d, "claude-continue.exe")
        open(exe, "w").close()
        pending = exe + update._PENDING_SUFFIX
        with open(pending, "w") as f:
            f.write("0.6.1")  # the swap landed: we ARE 0.6.1 now -> success, no warning
        with mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.__version__", "0.6.1"), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            warn = update.cleanup_stale_update()
        self.assertIsNone(warn)
        self.assertFalse(os.path.exists(pending))  # stamp still cleared

    def test_reaps_OLD_stale_update_temp_dir(self):
        # an OLD cc-update-* dir left by an interrupted apply_update is reaped next
        # launch. Isolate gettempdir so the production glob can't touch the real shared
        # temp, and keep a control dir to prove the reap is scoped to cc-update-*.
        isolated = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, isolated, True)
        leftover = os.path.join(isolated, "cc-update-abc123")
        survivor = os.path.join(isolated, "unrelated-dir")
        os.mkdir(leftover)
        os.mkdir(survivor)
        os.utime(leftover, (0, 0))  # make it ancient so the age-guard reaps it
        exe = os.path.join(isolated, "claude-continue.exe")
        open(exe, "w").close()
        with mock.patch("claude_continue.update.tempfile.gettempdir", return_value=isolated), \
             mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            update.cleanup_stale_update()
        self.assertFalse(os.path.exists(leftover))   # old cc-update-* reaped
        self.assertTrue(os.path.exists(survivor))    # unrelated dir untouched

    def test_does_NOT_reap_a_fresh_cc_update_dir(self):
        # a FRESH cc-update-* may be a concurrent instance's in-flight swap source —
        # the age-guard must leave it alone (reaping it would race that update).
        isolated = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, isolated, True)
        inflight = os.path.join(isolated, "cc-update-live99")
        os.mkdir(inflight)  # mtime = now
        exe = os.path.join(isolated, "claude-continue.exe")
        open(exe, "w").close()
        with mock.patch("claude_continue.update.tempfile.gettempdir", return_value=isolated), \
             mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            update.cleanup_stale_update()
        self.assertTrue(os.path.exists(inflight))    # fresh in-flight dir preserved

    def test_noop_when_no_old_present(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        exe = os.path.join(d, "claude-continue.exe")
        open(exe, "w").close()
        with mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            update.cleanup_stale_update()  # no .old -> silent no-op, no raise
        self.assertTrue(os.path.exists(exe))

    def test_does_not_delete_old_when_exe_missing(self):
        # a stranded rollback target: exe absent, the .old DIR is the only surviving copy
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "install")  # not created (exe missing)
        exe = os.path.join(install, "claude-continue.exe")
        old = install + ".old"
        os.makedirs(old)
        with mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"):
            update.cleanup_stale_update()
        self.assertTrue(os.path.exists(old))  # NEVER delete the only copy

    def test_locked_old_is_swallowed(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        install = os.path.join(d, "install")
        os.makedirs(install)
        exe = os.path.join(install, "claude-continue.exe")
        open(exe, "w").close()
        os.makedirs(install + ".old")
        with mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.sys.executable", exe), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"), \
             mock.patch("claude_continue.update.shutil.rmtree", side_effect=OSError("locked")):
            update.cleanup_stale_update()  # OSError swallowed, never raises

    def test_noop_from_source(self):
        # not frozen -> nothing to clean, never raises
        with mock.patch("claude_continue.update.is_frozen", return_value=False):
            update.cleanup_stale_update()


class TestDigestVerify(unittest.TestCase):
    def _file(self, content=b"payload"):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "f.bin")
        with open(p, "wb") as f:
            f.write(content)
        return p

    def test_match_passes(self):
        p = self._file(b"payload")
        update._verify_digest(p, "sha256:" + hashlib.sha256(b"payload").hexdigest())  # no raise

    def test_mismatch_raises(self):
        with self.assertRaises(update.UpdateError):
            update._verify_digest(self._file(b"payload"), "sha256:" + "0" * 64)

    def test_missing_digest_raises(self):
        with self.assertRaises(update.UpdateError):
            update._verify_digest(self._file(), None)

    def test_unsupported_algo_raises(self):
        with self.assertRaises(update.UpdateError):
            update._verify_digest(self._file(), "md5:deadbeef")


class TestSslContext(unittest.TestCase):
    def test_context_has_cas(self):
        # the context update.check/_download use must trust real CAs
        ctx = update._ssl_context()
        self.assertGreater(ctx.cert_store_stats().get("x509_ca", 0), 0)

    def test_frozen_merges_system_bundle_and_still_verifies(self):
        # when frozen we additively merge the OS bundle even if defaults loaded
        # some CAs; the context must still trust real CAs (and never fewer)
        with mock.patch.object(update, "is_frozen", return_value=True):
            ctx = update._ssl_context()
        self.assertGreater(ctx.cert_store_stats().get("x509_ca", 0), 0)
        self.assertTrue(ctx.check_hostname)               # verification not weakened
        self.assertEqual(ctx.verify_mode, __import__("ssl").CERT_REQUIRED)

    @unittest.skipUnless(any(os.path.exists(p) for p in update._CA_FALLBACKS),
                         "no system CA bundle present")
    def test_fallback_bundle_loads_into_empty_context(self):
        # simulate the frozen-app case: a context that starts with zero CAs, then
        # gets the system bundle loaded — proves the fallback file is usable.
        import ssl
        empty = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.assertEqual(empty.cert_store_stats().get("x509_ca", 0), 0)
        path = next(p for p in update._CA_FALLBACKS if os.path.exists(p))
        empty.load_verify_locations(cafile=path)
        self.assertGreater(empty.cert_store_stats().get("x509_ca", 0), 0)


class _FakeDownloadResp:
    """Fake urlopen() response for _download: served via shutil.copyfileobj, which
    calls .read(n) in a loop until it gets b"". Optionally raises mid-copy (after
    the given chunks) to simulate a connection dropping partway through a body."""
    def __init__(self, chunks, raise_after=None):
        self._chunks = list(chunks)
        self._raise_after = raise_after

    def read(self, n=-1):
        if self._chunks:
            return self._chunks.pop(0)
        if self._raise_after is not None:
            exc, self._raise_after = self._raise_after, None
            raise exc
        return b""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


_OK_URL = "https://github.com/x/y/releases/download/v1/z.zip"


class TestDownloadRetry(unittest.TestCase):
    def _http(self, code, reason="Error"):
        return urllib.error.HTTPError(_OK_URL, code, reason, None, None)

    def _dest(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        return os.path.join(d, "asset.zip")

    def test_transient_then_success(self):
        dest = self._dest()
        resp2 = _FakeDownloadResp([b"second-attempt-bytes"])
        sleeps = []
        with mock.patch("claude_continue.update._open_download",
                        side_effect=[self._http(504, "Gateway Time-out"), resp2]) as uo:
            update._download(_OK_URL, dest, 10.0, sleep=sleeps.append)
        self.assertEqual(uo.call_count, 2)
        self.assertEqual(sleeps, [1.0])
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"second-attempt-bytes")

    def test_a_redirect_off_the_allowlist_is_refused_before_the_body(self):
        dest = self._dest()
        resp = _FakeDownloadResp([b"payload-from-elsewhere"])
        resp.geturl = lambda: "http://example.invalid/asset.zip"
        with mock.patch("claude_continue.update._open_download", return_value=resp):
            with self.assertRaises(update.UpdateError):
                update._download(_OK_URL, dest, 10.0, sleep=lambda s: None)
        self.assertFalse(os.path.exists(dest))

    def _redirect(self, to):
        handler = update._CheckedRedirects()
        req = urllib.request.Request(_OK_URL)
        return handler.redirect_request(req, None, 302, "Found", {}, to)

    def test_each_redirect_hop_is_checked_before_it_is_followed(self):
        with self.assertRaises(update.UpdateError):
            self._redirect("https://example.invalid/asset.zip")
        with self.assertRaises(update.UpdateError):
            self._redirect("http://objects.githubusercontent.com/asset.zip")
        nxt = self._redirect("https://release-assets.githubusercontent.com/x/asset.zip")
        self.assertEqual(nxt.full_url, "https://release-assets.githubusercontent.com/x/asset.zip")

    def test_the_download_uses_the_checking_opener(self):
        handlers = []
        real = urllib.request.build_opener

        def build(*hs):
            handlers.extend(type(h) for h in hs)
            return real(*hs)

        with mock.patch("claude_continue.update.urllib.request.build_opener", build), \
             mock.patch("urllib.request.OpenerDirector.open", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                update._open_download(urllib.request.Request(_OK_URL), 1.0)
        self.assertIn(update._CheckedRedirects, handlers)

    def test_a_redirect_within_the_allowlist_is_followed(self):
        dest = self._dest()
        resp = _FakeDownloadResp([b"ok-bytes"])
        resp.geturl = lambda: "https://release-assets.githubusercontent.com/x/asset.zip"
        with mock.patch("claude_continue.update._open_download", return_value=resp):
            update._download(_OK_URL, dest, 10.0, sleep=lambda s: None)
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"ok-bytes")

    def test_non_transient_fails_immediately(self):
        dest = self._dest()
        sleeps = []
        with mock.patch("claude_continue.update._open_download",
                        side_effect=[self._http(404, "Not Found")]) as uo:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                update._download(_OK_URL, dest, 10.0, sleep=sleeps.append)
        self.assertEqual(cm.exception.code, 404)
        self.assertEqual(uo.call_count, 1)
        self.assertEqual(sleeps, [])

    def test_all_attempts_transient_raises_final(self):
        dest = self._dest()
        sleeps = []
        errs = [self._http(504, "Gateway Time-out") for _ in range(3)]
        with mock.patch("claude_continue.update._open_download", side_effect=errs) as uo:
            with self.assertRaises(urllib.error.HTTPError) as cm:
                update._download(_OK_URL, dest, 10.0, sleep=sleeps.append)
        self.assertIs(cm.exception, errs[-1])
        self.assertEqual(uo.call_count, 3)
        self.assertEqual(sleeps, [1.0, 2.0])

    def test_a_mangled_tls_record_mid_download_is_retried(self):
        """Reported live on v0.14.0:

            update failed: download failed: [SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC]
            decryption failed or bad record mac (_ssl.c:2580)

        A TLS record failing its MAC check means bytes were mangled in transit — a
        flaky link, or a TLS-intercepting security product rewriting the stream. It
        is per-connection, so a fresh connection normally succeeds. But ssl.SSLError
        is an OSError and NOT a URLError or ConnectionError, so it fell through
        every branch of _is_transient and failed the whole update on the first blip,
        while a plain connection reset was retried. A ~12 MB asset is plenty of
        surface for one bad record.
        """
        dest = self._dest()
        bad_mac = ssl.SSLError(
            1, "[SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC] decryption failed or bad record mac")
        resp = _FakeDownloadResp([b"clean-second-attempt"])
        sleeps = []
        with mock.patch("claude_continue.update._open_download",
                        side_effect=[bad_mac, resp]) as uo:
            update._download(_OK_URL, dest, 10.0, sleep=sleeps.append)
        self.assertEqual(uo.call_count, 2)
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"clean-second-attempt")

    def test_a_mangled_record_partway_through_the_body_is_retried(self):
        # the realistic shape: the handshake succeeds, then a record goes bad
        # somewhere inside 12 MB of payload
        dest = self._dest()
        resp1 = _FakeDownloadResp(
            [b"first-half"], raise_after=ssl.SSLError(1, "[SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC] bad"))
        resp2 = _FakeDownloadResp([b"whole-clean-body"])
        with mock.patch("claude_continue.update._open_download",
                        side_effect=[resp1, resp2]) as uo:
            update._download(_OK_URL, dest, 10.0, sleep=lambda s: None)
        self.assertEqual(uo.call_count, 2)
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"whole-clean-body")

    def test_a_truncated_body_is_retried(self):
        dest = self._dest()
        resp1 = _FakeDownloadResp([b"cut"], raise_after=http.client.IncompleteRead(b"cut"))
        resp2 = _FakeDownloadResp([b"complete"])
        with mock.patch("claude_continue.update._open_download",
                        side_effect=[resp1, resp2]) as uo:
            update._download(_OK_URL, dest, 10.0, sleep=lambda s: None)
        self.assertEqual(uo.call_count, 2)

    def test_a_certificate_failure_is_never_retried(self):
        # identity, not transport: retrying only delays the same answer, and would
        # paper over exactly the case the verification exists to catch
        dest = self._dest()
        sleeps = []
        with mock.patch("claude_continue.update._open_download",
                        side_effect=[ssl.SSLCertVerificationError("self-signed certificate")]) as uo:
            with self.assertRaises(ssl.SSLCertVerificationError):
                update._download(_OK_URL, dest, 10.0, sleep=sleeps.append)
        self.assertEqual(uo.call_count, 1)
        self.assertEqual(sleeps, [])

    def test_a_corrupted_body_is_re_fetched_not_failed_outright(self):
        # A body that arrives COMPLETE but wrong is the same corrupted-transfer
        # failure as one that dies mid-stream; it just announces itself one layer
        # later. Verifying outside the retry loop meant a single mangled byte
        # failed the whole update while a dropped connection got three tries.
        dest = self._dest()
        good = b"the real asset bytes"
        digest = "sha256:" + hashlib.sha256(good).hexdigest()
        bad = _FakeDownloadResp([b"corrupted-by-a-tls-proxy"])
        ok = _FakeDownloadResp([good])
        with mock.patch("claude_continue.update._open_download",
                        side_effect=[bad, ok]) as uo:
            update._download(_OK_URL, dest, 10.0, sleep=lambda s: None, digest=digest)
        self.assertEqual(uo.call_count, 2)
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), good)

    def test_a_checksum_that_never_matches_still_raises(self):
        # retrying must not weaken the integrity guarantee — a persistent mismatch
        # is still a hard failure, never an install
        dest = self._dest()
        digest = "sha256:" + hashlib.sha256(b"expected").hexdigest()
        resps = [_FakeDownloadResp([b"wrong"]) for _ in range(3)]
        with mock.patch("claude_continue.update._open_download", side_effect=resps) as uo:
            with self.assertRaises(update.UpdateError) as cm:
                update._download(_OK_URL, dest, 10.0, sleep=lambda s: None, digest=digest)
        self.assertIn("checksum mismatch", str(cm.exception))
        self.assertEqual(uo.call_count, 3)

    def test_only_a_checksum_mismatch_earns_a_re_fetch(self):
        # Narrowly a mismatch, not "any UpdateError": a release with no checksum to
        # verify against will never gain one by asking again, so retrying it just
        # burns three downloads before reporting the same thing.
        dest = self._dest()
        resps = [_FakeDownloadResp([b"body"]) for _ in range(3)]
        with mock.patch("claude_continue.update._open_download", side_effect=resps) as uo:
            with self.assertRaises(update.UpdateError) as cm:
                update._download(_OK_URL, dest, 10.0, sleep=lambda s: None, digest="")
        self.assertIn("no checksum", str(cm.exception))
        self.assertEqual(uo.call_count, 1)  # not retried

    def test_no_digest_given_skips_verification(self):
        dest = self._dest()
        with mock.patch("claude_continue.update._open_download",
                        side_effect=[_FakeDownloadResp([b"anything"])]) as uo:
            update._download(_OK_URL, dest, 10.0, sleep=lambda s: None)
        self.assertEqual(uo.call_count, 1)

    def test_partial_body_does_not_survive_a_failed_attempt(self):
        dest = self._dest()
        # attempt 1: writes some bytes, then the connection drops mid-copy (transient).
        resp1 = _FakeDownloadResp([b"partial-junk"], raise_after=urllib.error.URLError("connection reset"))
        # attempt 2: succeeds cleanly.
        resp2 = _FakeDownloadResp([b"full-good-bytes"])
        sleeps = []
        with mock.patch("claude_continue.update._open_download", side_effect=[resp1, resp2]) as uo:
            update._download(_OK_URL, dest, 10.0, sleep=sleeps.append)
        self.assertEqual(uo.call_count, 2)
        self.assertEqual(sleeps, [1.0])
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"full-good-bytes")


class TestUrlGuard(unittest.TestCase):
    def test_rejects_foreign_host(self):
        with self.assertRaises(update.UpdateError):
            update._check_url("https://evil.example.com/x.zip")

    def test_rejects_plain_http(self):
        with self.assertRaises(update.UpdateError):
            update._check_url("http://github.com/x.zip")

    def test_allows_github_hosts(self):
        update._check_url("https://github.com/MikkoNumminen/claude-continue/releases/download/v1/x.zip")
        update._check_url("https://objects.githubusercontent.com/x")
        update._check_url("https://release-assets.githubusercontent.com/x")


@unittest.skipUnless(shutil.which("ditto"), "needs ditto (macOS)")
class TestMacosSwap(unittest.TestCase):
    def test_replaces_bundle(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        # synthetic "new" app -> zip
        new_src = os.path.join(tmp, "src", "claude-continue.app", "Contents", "MacOS")
        os.makedirs(new_src)
        with open(os.path.join(new_src, "claude-continue"), "w") as f:
            f.write("newbin")
        zip_path = os.path.join(tmp, "new.zip")
        subprocess.run(["ditto", "-c", "-k", "--keepParent",
                        os.path.join(tmp, "src", "claude-continue.app"), zip_path], check=True)
        # existing installed bundle with a marker that must disappear
        bundle = os.path.join(tmp, "install", "claude-continue.app")
        os.makedirs(os.path.join(bundle, "Contents"))
        with open(os.path.join(bundle, "Contents", "old-marker"), "w") as f:
            f.write("OLD")

        out = update._apply_macos(zip_path, os.path.join(tmp, "work"), False, bundle)

        self.assertEqual(out, bundle)
        self.assertTrue(os.path.exists(os.path.join(bundle, "Contents", "MacOS", "claude-continue")))
        self.assertFalse(os.path.exists(os.path.join(bundle, "Contents", "old-marker")))
        self.assertFalse(os.path.exists(bundle + ".old"))


@unittest.skipUnless(shutil.which("ditto"), "needs ditto (macOS)")
class TestMacosRollback(unittest.TestCase):
    def test_install_failure_restores_old_bundle(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        new_src = os.path.join(tmp, "src", "claude-continue.app", "Contents", "MacOS")
        os.makedirs(new_src)
        with open(os.path.join(new_src, "claude-continue"), "w") as f:
            f.write("newbin")
        zip_path = os.path.join(tmp, "new.zip")
        subprocess.run(["ditto", "-c", "-k", "--keepParent",
                        os.path.join(tmp, "src", "claude-continue.app"), zip_path], check=True)
        bundle = os.path.join(tmp, "install", "claude-continue.app")
        os.makedirs(os.path.join(bundle, "Contents"))
        with open(os.path.join(bundle, "Contents", "old-marker"), "w") as f:
            f.write("OLD")

        real_run = subprocess.run
        calls = {"n": 0}

        def fake_run(args, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return real_run(args, **kw)        # let the extract succeed
            raise subprocess.CalledProcessError(1, args)  # fail the install ditto

        with mock.patch.object(update.subprocess, "run", fake_run):
            with self.assertRaises(update.UpdateError):
                update._apply_macos(zip_path, os.path.join(tmp, "work"), False, bundle)

        # old bundle is back, intact; no orphaned .old
        self.assertTrue(os.path.exists(os.path.join(bundle, "Contents", "old-marker")))
        self.assertFalse(os.path.exists(bundle + ".old"))


class TestApplyContract(unittest.TestCase):
    def test_failed_extract_raises_updateerror_not_raw(self):
        # honors apply_update's "raises UpdateError on any problem" contract, so
        # `claude-continue update --apply` reports cleanly instead of a traceback
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        bundle = os.path.join(tmp, "install", "claude-continue.app")
        os.makedirs(bundle)  # exists, but extract will fail before any rename

        def fail_run(args, **kw):
            raise subprocess.CalledProcessError(1, args)  # ditto extract blows up

        with mock.patch.object(update.subprocess, "run", fail_run):
            with self.assertRaises(update.UpdateError):
                update._apply_macos("/nope.zip", os.path.join(tmp, "work"), False, bundle)
        self.assertTrue(os.path.isdir(bundle))            # untouched: extract failed first
        self.assertFalse(os.path.exists(bundle + ".old"))


class TestTheCmdHelperCommandLine(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "runs cmd.exe")
    def test_a_helper_under_a_profile_folder_cmd_would_split_still_runs(self):
        # ["cmd", "/c", path]: cmd dropped the quotes around a path with a space and
        # ( ) @, ran other commands, and never the helper (Update and Remove said
        # they were under way). The helper here only writes a file. (The "!" is kept
        # whole by /v:off only where delayed expansion is on in the registry, which a
        # test can't set without changing the machine: test_the_path_is_one_quoted_word
        # pins /v:off.)
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        folder = os.path.join(base, "John (Work) @x!")
        os.mkdir(folder)
        out, script = os.path.join(base, "ran.txt"), os.path.join(folder, "h.cmd")
        with open(script, "w", newline="") as f:
            f.write('@echo ok> "%s"\r\n' % out)
        subprocess.run(update.cmd_script_command(script), cwd=base, timeout=60,
                       stdin=subprocess.DEVNULL, capture_output=True)
        self.assertTrue(os.path.exists(out))

    def test_the_path_is_one_quoted_word(self):
        self.assertEqual(update.cmd_script_command(r"C:\T\a b\h.cmd"),
                         'cmd /d /v:off /s /c ""C:\\T\\a b\\h.cmd""')


class TestMacosRelauncherCap(unittest.TestCase):
    def test_wait_loop_is_capped(self):
        # the relaunch helper must not wait forever on a recycled/never-dying PID
        with mock.patch("claude_continue.update.subprocess.Popen") as popen, \
             mock.patch("claude_continue.update.osenv.detached_popen_kwargs", return_value={}):
            update._spawn_macos_relauncher("/Applications/claude-continue.app")
        path = popen.call_args[0][0][1]  # Popen(["/bin/sh", <path>], ...)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        with open(path) as f:
            script = f.read()
        self.assertIn("kill -0", script)
        self.assertIn("[ $i -lt 100 ]", script)  # bounded loop, not an infinite kill -0 wait
        # and it goes with its private folder, not leaving it behind empty (U21)
        self.assertTrue(script.endswith(update._SH_DELETE_SELF_AND_FOLDER))
        self.assertIn('rmdir "$(dirname "$0")"', update._SH_DELETE_SELF_AND_FOLDER)


class TestMacosRollbackFailure(unittest.TestCase):
    def test_failed_restore_surfaces_accurate_error(self):
        # if the rollback's restore (rename backup -> bundle) ALSO fails, surface an
        # UpdateError naming the stranded backup, not a raw OSError that hides the cause.
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        work = os.path.join(tmp, "work")
        os.makedirs(os.path.join(work, "claude-continue.app"))  # the "extracted" new app
        bundle = os.path.join(tmp, "install", "claude-continue.app")
        os.makedirs(os.path.join(bundle, "Contents"))
        n = {"run": 0}

        def fake_run(args, **kw):
            n["run"] += 1
            if n["run"] == 1:
                return subprocess.CompletedProcess(args, 0)   # ditto extract: ok (no-op)
            raise subprocess.CalledProcessError(1, args)       # ditto install: fail -> rollback

        real_rename = os.rename

        def fake_rename(src, dst):
            if str(src).endswith(".old"):                      # the rollback RESTORE
                raise OSError("restore denied")
            return real_rename(src, dst)                       # the move-aside: real

        with mock.patch.object(update.subprocess, "run", fake_run), \
             mock.patch.object(update.os, "rename", fake_rename):
            with self.assertRaises(update.UpdateError) as cm:
                update._apply_macos("/nope.zip", work, False, bundle)
        msg = str(cm.exception)
        self.assertIn(".old", msg)        # names the stranded backup
        self.assertIn("manually", msg)


if __name__ == "__main__":
    unittest.main()


class TestTlsTransportHint(unittest.TestCase):
    """After every retry is spent, a bad record MAC is almost never the network —
    it is something re-encrypting the stream. Without a hint the user is left with
    `_ssl.c:2580` in the one component they cannot fix by updating."""

    def test_names_the_likely_cause_and_a_way_out(self):
        hint = update.tls_transport_hint(
            ssl.SSLError(1, "[SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC] bad record mac"))
        self.assertIn("antivirus", hint)
        self.assertIn("VPN", hint)
        self.assertIn(update.RELEASES_PAGE, hint)

    def test_silent_for_a_certificate_failure(self):
        # that is an identity problem; blaming antivirus would misdirect
        self.assertEqual(update.tls_transport_hint(ssl.SSLCertVerificationError()), "")

    def test_silent_for_non_tls_errors(self):
        self.assertEqual(update.tls_transport_hint(urllib.error.URLError("reset")), "")
        self.assertEqual(update.tls_transport_hint(OSError("disk full")), "")

    def test_apply_update_surfaces_the_hint(self):
        info = update.UpdateInfo(current="0.14.0", latest="v0.14.1", newer=True,
                                 asset_name="claude-continue-windows-x64.zip",
                                 asset_url=_OK_URL, asset_digest="sha256:" + "0" * 64)
        bad = ssl.SSLError(1, "[SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC] bad record mac")
        with mock.patch("claude_continue.update.is_frozen", return_value=True),              mock.patch("claude_continue.update._open_download", side_effect=bad),              mock.patch("claude_continue.update.time.sleep"):
            with self.assertRaises(update.UpdateError) as cm:
                update.apply_update(info, relaunch=False)
        self.assertIn("antivirus", str(cm.exception))


class TestATempFolderTheHelperCantRunFrom(unittest.TestCase):
    def test_update_refuses_it_before_downloading(self):
        info = update.UpdateInfo(current="0.14.0", latest="v0.14.1", newer=True,
                                 asset_name="claude-continue-windows-x64.zip",
                                 asset_url=_OK_URL, asset_digest="sha256:" + "0" * 64)
        with mock.patch("claude_continue.update.is_frozen", return_value=True), \
             mock.patch("claude_continue.update.osenv.detect", return_value="windows"), \
             mock.patch("claude_continue.update.tempfile.gettempdir",
                        return_value=r"C:\Users\50%\AppData\Local\Temp"), \
             mock.patch("claude_continue.update._download") as download:
            with self.assertRaises(update.UpdateError) as cm:
                update.apply_update(info, relaunch=False)
        download.assert_not_called()
        self.assertIn("temp folder", str(cm.exception))


class TestUnverifiableAssetIsRefused(unittest.TestCase):
    """The invariant: never install what could not be verified.

    Moving the checksum inside _download's retry loop quietly broke this — that
    function treats digest=None as "no verification requested", which is right for
    a direct caller and catastrophic as the only gate. A release whose API entry
    carries no digest went from refused to installed-unverified.
    """

    def _info(self, digest):
        return update.UpdateInfo(current="0.14.0", latest="v0.14.1", newer=True,
                                 asset_name="claude-continue-windows-x64.zip",
                                 asset_url=_OK_URL, asset_digest=digest)

    def _run(self, info):
        # apply_update mkdtemps internally and, on Windows, hands that dir to the
        # detached swap helper rather than removing it — so mocking the helper out
        # leaves it behind. Point mkdtemp at a directory this test owns.
        owned = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, owned, True)
        # bind the REAL mkdtemp before patching: update.tempfile IS the tempfile
        # module, so a lambda calling tempfile.mkdtemp would call the patch itself
        real_mkdtemp = tempfile.mkdtemp
        with mock.patch("claude_continue.update.tempfile.mkdtemp",
                        side_effect=lambda **kw: real_mkdtemp(dir=owned)),              mock.patch("claude_continue.update.is_frozen", return_value=True),              mock.patch("claude_continue.update._open_download",
                        side_effect=lambda *a, **k: _FakeDownloadResp([b"payload"])),              mock.patch("claude_continue.update._apply_windows_dir", return_value="INSTALLED"),              mock.patch("claude_continue.update._apply_macos", return_value="INSTALLED"),              mock.patch("claude_continue.update.osenv.detect", return_value="windows"),              mock.patch("claude_continue.update.time.sleep"):
            return update.apply_update(info, relaunch=False)

    def test_no_digest_is_refused_not_installed(self):
        with self.assertRaises(update.UpdateError) as cm:
            self._run(self._info(None))
        self.assertIn("no checksum", str(cm.exception))

    def test_empty_digest_is_refused(self):
        with self.assertRaises(update.UpdateError):
            self._run(self._info(""))

    def test_a_matching_digest_installs(self):
        good = "sha256:" + hashlib.sha256(b"payload").hexdigest()
        self.assertEqual(self._run(self._info(good)), "INSTALLED")

    def test_a_mismatched_digest_is_refused(self):
        with self.assertRaises(update.UpdateError) as cm:
            self._run(self._info("sha256:" + "0" * 64))
        self.assertIn("checksum mismatch", str(cm.exception))
