"""Windows Task Scheduler backend (the launchd equivalent on Windows/WSL).

Registers ``claude-continue watch`` to run at logon via ``schtasks``. Under WSL
the task lives on the Windows side and drives the loop back into the distro with
``wsl.exe -d <distro> -e claude-continue watch`` (schtasks itself is reached
through WSL interop).
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import osenv

TASK_NAME = "claude-continue"


def _schtasks() -> str:
    return shutil.which("schtasks") or shutil.which("schtasks.exe") or "schtasks.exe"


def _run(cmd, timeout=20):
    try:
        # errors="replace": schtasks.exe answers in the console code page, which
        # under WSL's UTF-8 locale need not decode (a task named in another script).
        return subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", "timed out after %ss" % timeout)
    except FileNotFoundError as e:
        return subprocess.CompletedProcess(cmd, 127, "", "schtasks not found: %s" % e)
    except OSError as e:
        return subprocess.CompletedProcess(cmd, 1, "", str(e))


def _inner_argv(launch_argv, watch_flags) -> list:
    return list(launch_argv) + ["watch"] + list(watch_flags)


def _argv_quote(arg: str) -> str:
    """Quote one token per the ``CommandLineToArgvW`` / MSVC-runtime rules the target
    exe parses: wrap in double quotes, escape an embedded ``"`` as ``\\"``, and double
    any run of backslashes that immediately precedes a ``"`` (incl. the closing one)."""
    out = ['"']
    backslashes = 0
    for ch in arg:
        if ch == "\\":
            backslashes += 1
            continue
        if ch == '"':
            out.append("\\" * (backslashes * 2 + 1))  # double the run, +1 to escape the "
            out.append('"')
        else:
            if backslashes:
                out.append("\\" * backslashes)
            out.append(ch)
        backslashes = 0
    out.append("\\" * (backslashes * 2))  # backslashes before the closing " must be doubled
    out.append('"')
    return "".join(out)


# cmd.exe metacharacters that a leading ^ makes literal. '%' is NOT here — caret does
# not make it literal in a batch; it's doubled to %% instead.
_CMD_META = set('()!^"<>&|')


def _cmd_arg(arg: str) -> str:
    """Embed an *argument* in a console-less ``.cmd`` so BOTH parsers that run in series
    deliver the exact original token. cmd.exe's batch layer runs first; the exe's
    ``CommandLineToArgvW`` second. We argv-quote for the exe, then CARET-escape every
    cmd metacharacter — INCLUDING the quotes — so cmd's quote-state never engages and no
    operator (``& | < >``) can be live (the trap a plain ``\\"`` falls into: it flips
    cmd's quote-state and re-exposes operators). ``%`` is doubled so the exe gets a
    literal percent. After cmd strips the carets, the exe re-parses the argv-quoted form."""
    out = []
    for ch in _argv_quote(arg):
        if ch in _CMD_META:
            out.append("^")
        out.append(ch)
    return "".join(out).replace("%", "%%")


def _cmd_command(path: str) -> str:
    """The command (argv[0]) needs REAL quotes so cmd can resolve a spaced path — its
    quotes MUST engage cmd's quote-state (caret-escaping them would hide the command from
    cmd). A program path can't contain ``" < > |``; ``& ^ ( )`` are literal inside the
    real quotes; ``%`` is doubled."""
    return '"' + path.replace("%", "%%") + '"'


def wrapper_body(inner, *, wsl: bool) -> str:
    """Contents of the wrapper script the task invokes.

    We point schtasks /tr at a single wrapper path (not a full command line),
    which sidesteps schtasks's fragile /tr quoting — the real command, with all
    its spaces/quotes, lives inside the wrapper where we control the quoting.
    """
    if wsl:
        return "#!/bin/sh\nexec " + " ".join(shlex.quote(a) for a in inner) + "\n"
    # NOT list2cmdline: it quotes for the exe's argv parser but not for cmd.exe's batch
    # layer (% expansion, & | < > operators, quote-state flips). argv[0] is the command
    # (real-quoted so cmd resolves a spaced path); the rest are caret-escaped args.
    parts = [_cmd_command(inner[0])] + [_cmd_arg(a) for a in inner[1:]]
    return "@echo off\r\n" + " ".join(parts) + "\r\n"


def wrapper_path() -> Path:
    if osenv.is_wsl():
        return Path.home() / ".config" / "claude-continue" / "run.sh"
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return Path(base) / "claude-continue" / "run.cmd"


def tr_value(wrapper: str, *, wsl: bool, distro: str) -> str:
    """The /tr value: a single wrapper path on Windows, or a wsl.exe invocation
    of the wrapper (no embedded spaces beyond the well-behaved path) on WSL."""
    if wsl:
        argv = ["wsl.exe"] + (["-d", distro] if distro else []) + ["-e", "/bin/sh", wrapper]
        return subprocess.list2cmdline(argv)
    # Quote the action so Task Scheduler parses a spaced install path correctly
    # (e.g. %LOCALAPPDATA% under "C:\Users\First Last\..."). The wrapper path is
    # app-controlled; quoting an unspaced path is harmless.
    return '"%s"' % wrapper


def _stage_wrapper(launch_argv, watch_flags) -> str:
    """Write the wrapper to a new file of its own beside where it goes: the path.
    Nothing there is touched (the name is unique, made by this call), and a write
    that fails leaves no file behind."""
    inner = _inner_argv(launch_argv, watch_flags)
    body = wrapper_body(inner, wsl=osenv.is_wsl())
    path = wrapper_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, staged = tempfile.mkstemp(prefix=path.stem + "-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as f:
            f.write(body)
        if osenv.is_wsl():
            os.chmod(staged, 0o755)
    except BaseException:
        try:
            os.unlink(staged)
        except OSError:
            pass
        raise
    return staged


def install(launch_argv, watch_flags, cfg) -> str:
    # The task is created last, after the new wrapper is in place, and a failure at
    # a step puts back what was there: the old wrapper (moved aside under a name of
    # its own, never read or rewritten) or none. So a failed install doesn't change
    # what an old task runs, leave a task it made without its wrapper (one uninstall
    # can't see: the wrapper marks a task that may be there), or delete a task. A
    # first install whose /create failed for certain drops its wrapper when a
    # listing that ran shows no task; one whose /create timed out or was cut off
    # keeps it (the task may have been made). Nothing that may hold the previous
    # wrapper is deleted on a failure: an interrupt during the clean-up leaves files
    # behind, never loses one.
    try:
        staged = _stage_wrapper(launch_argv, watch_flags)
    except OSError as e:
        raise RuntimeError("couldn't write the wrapper (%s); nothing was changed" % e) from e
    path = wrapper_path()
    wrapper = str(path)
    tr = tr_value(wrapper, wsl=osenv.is_wsl(), distro=os.environ.get("WSL_DISTRO_NAME", ""))
    aside = reserved = None  # the old wrapper's name aside, and that name's empty file
    moving = placing = False  # the move aside, and the new one's, were begun
    step = "moving the old wrapper aside"
    rc = None  # /create's exit, once it returned
    try:
        there = _gone(wrapper)
        if there is None:
            raise OSError("can't read whether %s is there" % wrapper)
        if not there:
            fd, aside = tempfile.mkstemp(prefix=path.stem + "-", suffix=".old",
                                         dir=str(path.parent))
            try:
                reserved = os.fstat(fd)
            finally:
                os.close(fd)  # closed first: Windows can't delete an open file
            moving = True  # set before: an interrupt as the move returns is seen
            os.replace(wrapper, aside)
        step = "putting the new wrapper in place"
        placing = True
        os.replace(staged, wrapper)
        argv = [_schtasks(), "/create", "/tn", TASK_NAME, "/tr", tr,
                "/sc", "onlogon", "/rl", "highest", "/f"]
        step = "creating the task"  # from here /create may have run
        proc = _run(argv)
        rc = proc.returncode
        if rc != 0:
            raise RuntimeError(
                "schtasks /create failed (%d): %s"
                % (rc, (proc.stderr or proc.stdout or "").strip()))
    except BaseException as e:
        try:
            left = _undo(wrapper, staged, aside, reserved, moving, placing,
                         asked=step == "creating the task", rc=rc)
        except BaseException:
            # cut off while putting back: say where each wrapper may be, naming a
            # file as the new one only where the new one may have gone
            _say("install stopped: " + _cut_off_note(wrapper, staged, aside, moving,
                                                     placing, step == "creating the task",
                                                     rc))
            raise
        if not isinstance(e, Exception):  # an interrupt stays one: what is left is said
            if left:
                _say("install stopped; %s" % left)
            raise
        if isinstance(e, RuntimeError) and not left:
            raise
        why = str(e) if isinstance(e, RuntimeError) else "%s failed (%s)" % (step, e)
        raise RuntimeError("%s; %s" % (why, left or "nothing was changed")) from e
    if aside and os.path.lexists(aside):
        try:
            os.unlink(aside)  # the previous wrapper, replaced by one whose task exists
        except OSError:
            pass
    return tr


def _task_note(asked, rc) -> str:
    """What a failed first install says of a task /create may have made."""
    if not asked:
        return ""
    if rc == 0:
        return " (a %s task was made, and runs it at logon; run uninstall to remove it)" \
            % TASK_NAME
    return (" (a %s task may have been made, and would run it at logon; run uninstall "
            "to remove it)" % TASK_NAME)


def _cut_off_note(wrapper, staged, aside, moving, placing, asked, rc) -> str:
    """Where each wrapper may be when putting back was itself cut off."""
    if placing:
        if aside:
            # putting back moves the old one over the new: whether the name aside
            # is still there tells which one is at wrapper
            return ("the previous wrapper is at %s, or at %s if that is gone; the new "
                    "one at %s, or at %s while %s is there"
                    % (aside, wrapper, staged, wrapper, aside))
        return "the new wrapper is at %s or %s%s" % (staged, wrapper, _task_note(asked, rc))
    if moving:  # the new one never left its staged name, so what is at wrapper is old
        return ("the previous wrapper is at %s, or at %s if that is gone; the new one "
                "at %s" % (wrapper, aside, staged))
    empty = ("; %s is an empty placeholder" % aside) if aside else ""
    return ("the previous wrapper, if any, is untouched at %s; the new one is at %s%s"
            % (wrapper, staged, empty))


def _undo(wrapper, staged, aside, reserved, moving, placing, *, asked, rc) -> str:
    """Put back what a failed install changed. What happened is read from the files,
    not from flags set after each step (an interrupt can land between a move and its
    flag): the new wrapper is in place once its staged file is gone; the old one was
    moved once the new one's placing began, else when the wrapper's own name is
    gone. A reading that fails changes nothing it can't be sure of (an old wrapper
    surely moved aside is still put back), and every file left is named. Empty
    when all is as it was, else what is left where."""
    placed = _gone(staged) if placing else False
    # The new one is placed only after the move aside returned, so a placing begun
    # means the old one moved. Before that, the move is read from the wrapper's own
    # name: gone (moved), there (not moved), or can't tell. (Not from the name aside
    # being another file than the one reserved: file ids aren't sure on every file
    # system, and a miss there would put the empty reservation over the old one.)
    if not moving:
        moved = False
    elif placing:
        moved = True
    else:
        moved = _gone(wrapper)
    if moved is None:
        return ("what the failed install left couldn't be read; nothing more was "
                "changed: the previous wrapper is at %s or %s, the new one at %s or %s"
                % (aside, wrapper, staged, wrapper))
    if placed is None:
        # the old one surely moved (placing began after its move): put it back,
        # whatever the new one did; the new one is left where it may be
        task = _task_note(asked, rc)
        if not moved:
            return ("what the failed install left couldn't be read; nothing more was "
                    "changed: the new wrapper is at %s or %s%s" % (staged, wrapper, task))
        try:
            os.replace(aside, wrapper)
        except OSError as e:
            return ("the previous wrapper couldn't be put back (%s): it is at %s, and "
                    "the new one at %s or %s, where the task may run it; move the "
                    "previous one to %s" % (e, aside, staged, wrapper, wrapper))
        return ("the previous wrapper is back at %s; the new one may be left at %s"
                % (wrapper, staged))
    if moved:
        try:
            os.replace(aside, wrapper)  # the old one back, over the new one if placed
        except OSError as e:
            if placed:
                return ("the previous wrapper couldn't be put back (%s): it is at %s, "
                        "and the task runs the new one; move it to %s"
                        % (e, aside, wrapper))
            return ("neither wrapper could be put in place (%s): the previous one is "
                    "at %s and the new one at %s; move one of them to %s"
                    % (e, aside, staged, wrapper))
    elif aside and (not moving or (reserved and _same_file(aside, reserved))):
        # the empty name reserved, never used: surely so before the move began
        # (a miss after it keeps it)
        _unlink_quietly(aside)
    if placed and not moving:
        # a first install: none was there. Dropped unless a task may have been made:
        # kept after a /create that timed out (124) or was cut off (no exit), and
        # after one that failed for certain while a listing shows the task
        dropped = "kept"
        if not asked:
            _unlink_quietly(wrapper)
            if _gone(wrapper) is not True:
                dropped = "stuck"
        elif rc not in (None, 0, 124):  # failed for certain (0: an interrupt after it)
            dropped = _drop_if_no_task(wrapper)
        if dropped == "stuck":
            _unlink_quietly(staged)
            return ("no task was made, but the new wrapper at %s couldn't be deleted; "
                    "delete it" % wrapper)
        if dropped == "kept" and asked:
            _unlink_quietly(staged)
            return ("the new wrapper is kept at %s: a %s task may have been made, and "
                    "would run it at logon; run uninstall to remove it"
                    % (wrapper, TASK_NAME))
    _unlink_quietly(staged)
    return ""


def _say(text) -> None:
    """A line on stderr, when there is one (the windowed build has none)."""
    if sys.stderr is None:
        return
    try:
        sys.stderr.write("claude-continue: %s\n" % text)
    except (OSError, ValueError):
        pass


def _gone(name):
    """True when ``name`` is not there, False when it is, None when that can't be
    read (os.path.lexists says False for both)."""
    try:
        os.lstat(name)
    except FileNotFoundError:
        return True
    except OSError:
        return None
    return False


def _same_file(name, st) -> bool:
    try:
        return os.path.samestat(os.lstat(name), st)
    except OSError:
        return False


def _unlink_quietly(name) -> None:
    if name and os.path.lexists(name):
        try:
            os.unlink(name)
        except OSError:
            pass


def _drop_if_no_task(wrapper) -> str:
    """A first install whose /create failed for certain: its wrapper goes only when
    a listing that ran shows no task. "dropped", "kept" (a task is listed, or the
    listing failed) or "stuck" (no task, but the wrapper couldn't be deleted)."""
    listing = _run([_schtasks(), "/query", "/fo", "csv", "/nh"])
    if listing.returncode == 0 and not _listed(listing.stdout):
        _unlink_quietly(wrapper)
        return "dropped" if _gone(wrapper) is True else "stuck"
    return "kept"


def _listed(csv_text: str) -> bool:
    """Whether ``schtasks /query /fo csv /nh`` output names our task (its first
    column, "\\claude-continue" at the root)."""
    want = "\\" + TASK_NAME.lower()
    for line in (csv_text or "").splitlines():
        first = line.split(",", 1)[0].strip().strip('"').lower()
        if first == want:
            return True
    return False


def uninstall(purge=False) -> bool:
    """Delete the task: True if it was deleted, False if there was none. Raises
    RuntimeError when the delete fails and the task can't be shown to be gone
    (access denied, a timeout): that is not "nothing to uninstall", and the wrapper
    it runs is kept."""
    proc = _run([_schtasks(), "/delete", "/tn", TASK_NAME, "/f"])
    if proc.returncode != 0:
        # Gone only when a listing of every task, which did run, lacks it, and no
        # wrapper of ours is left: a query of the one task fails the same way for
        # "not there" and "denied", and a listing can leave out a task the user may
        # not read (one made elevated). The wrapper is in place before an
        # install creates its task, and deleted after a delete that worked, so it
        # marks a task that may be there.
        # (Messages are localized: no text is matched.)
        listing = _run([_schtasks(), "/query", "/fo", "csv", "/nh"])
        listed = listing.returncode != 0 or _listed(listing.stdout)
        if listed or wrapper_path().exists():
            why = "schtasks /delete failed (%d): %s" % (
                proc.returncode, (proc.stderr or proc.stdout or "").strip() or "no message")
            if not listed:
                # Not in a listing, but the wrapper is: a task we may not read, or
                # one already gone (deleted by hand, or an install that failed).
                why = why.rstrip(". ") + (
                    ". If Task Scheduler shows no %s task (you deleted it, or it was "
                    "never created), delete %s and run this again."
                    % (TASK_NAME, wrapper_path()))
            raise RuntimeError(why)
    # also clean up the wrapper script we wrote at install time
    try:
        wrapper_path().unlink()
    except OSError:
        pass
    return proc.returncode == 0


def describe():
    """Return (state_word, detail) where state_word ∈ {absent, running, installed}."""
    proc = _run([_schtasks(), "/query", "/tn", TASK_NAME, "/fo", "LIST", "/v"])
    if proc.returncode != 0:
        return ("absent", "no scheduled task registered")
    for line in (proc.stdout or "").splitlines():
        if line.strip().lower().startswith("status:"):
            st = line.split(":", 1)[1].strip()
            word = "running" if st.lower() == "running" else "installed"
            return (word, "Task Scheduler: %s" % st)
    return ("installed", "scheduled task registered")
