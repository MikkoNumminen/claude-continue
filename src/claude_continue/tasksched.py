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


def _write_wrapper(launch_argv, watch_flags) -> str:
    inner = _inner_argv(launch_argv, watch_flags)
    path = wrapper_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Written beside it, then swapped in: write_text empties a file before it
    # encodes, so a flag the code page can't encode left the wrapper a task runs
    # empty (and a first install left an empty one that made uninstall refuse).
    new = path.with_name(path.name + ".new")
    try:
        new.write_text(wrapper_body(inner, wsl=osenv.is_wsl()))
        if osenv.is_wsl():
            os.chmod(new, 0o755)
        os.replace(new, path)
    except BaseException:
        try:
            new.unlink()
        except OSError:
            pass
        raise
    return str(path)


def install(launch_argv, watch_flags, cfg) -> str:
    # A wrapper already there may be run by a task now (one a listing may not show):
    # whatever happens below, it is never dropped.
    existed = os.path.lexists(str(wrapper_path()))
    wrapper = _write_wrapper(launch_argv, watch_flags)
    tr = tr_value(wrapper, wsl=osenv.is_wsl(), distro=os.environ.get("WSL_DISTRO_NAME", ""))
    proc = _run([
        _schtasks(), "/create", "/tn", TASK_NAME, "/tr", tr,
        "/sc", "onlogon", "/rl", "highest", "/f",
    ])
    if proc.returncode != 0:
        # The wrapper marks a task that may be there (see uninstall). One this
        # attempt made is dropped when a listing that ran shows no task, or every
        # later uninstall would refuse. One that was there is left (with what this
        # attempt wrote into it, as a failed re-install always left it).
        if not existed:
            listing = _run([_schtasks(), "/query", "/fo", "csv", "/nh"])
            if listing.returncode == 0 and not _listed(listing.stdout):
                try:
                    wrapper_path().unlink()
                except OSError:
                    pass
        raise RuntimeError(
            "schtasks /create failed (%d): %s" % (proc.returncode, (proc.stderr or proc.stdout or "").strip())
        )
    return tr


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
        # not read (one made elevated). The wrapper is written at install and
        # deleted after a delete that worked (or by an install that wrote it new,
        # failed, and saw no task listed), so it marks a task that may be there.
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
