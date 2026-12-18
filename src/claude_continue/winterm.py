"""Best-effort keystroke injection into a Windows terminal window.

The Windows/WSL analogue of the macOS iTerm2 broadcast. There is no reliable,
per-tab "type into a session" API on Windows, so this activates a window by
title and uses ``WScript.Shell.SendKeys`` via PowerShell (built in, no extra
deps; reachable from WSL through ``powershell.exe`` interop).

Fragile by nature — it needs the target window present and steals focus while
sending. It is opt-in (``--keystroke``); the headless ``--exec`` path is the
reliable default on Windows.
"""

from __future__ import annotations

import ntpath
import shutil
import subprocess
from typing import NamedTuple, Optional

from . import osenv

DEFAULT_WINDOW_TITLE = "Windows Terminal"

# SendKeys treats these as metacharacters; each must be wrapped in braces to be literal.
_SENDKEYS_META = set("+^%~(){}[]")


def _escape_sendkeys(text: str) -> str:
    return "".join("{%s}" % c if c in _SENDKEYS_META else c for c in text)


# PowerShell takes the typographic single quotes for ' too: a tab title like
# "Fix user’s login" ended the string, and the fire failed (or, with crafted
# text, ran the rest as code).
_PS_SINGLE_QUOTES = "'\u2018\u2019\u201a\u201b"


def _ps_quote(s: str) -> str:
    # single-quoted PowerShell string: double every character PowerShell reads as a
    # single quote
    return "".join(c * 2 if c in _PS_SINGLE_QUOTES else c for c in s)


def _ps_string(s: str) -> str:
    """``s`` as a PowerShell expression with no double quote in it (see
    ``_helper_member``): single-quoted pieces joined by ``[char]34``."""
    return "(%s)" % " + [string][char]34 + ".join(
        "'%s'" % _ps_quote(part) for part in s.split('"'))


# Compiled by Add-Type in build_script and in the doctor's window lister: lists the
# visible top-level windows, finds those whose title AppActivate would take for the
# target (equal, starts with, ends with) together with the titles they had at that
# moment (Seen), and reads the foreground window. One line of C#, inside a PowerShell
# single-quoted string.
_FG_HELPER = (
    "public delegate bool P(IntPtr h, IntPtr l); "
    "[DllImport(\"user32.dll\")] static extern bool EnumWindows(P f, IntPtr l); "
    "[DllImport(\"user32.dll\")] static extern bool IsWindowVisible(IntPtr h); "
    "[DllImport(\"user32.dll\")] public static extern IntPtr GetForegroundWindow(); "
    "[DllImport(\"user32.dll\", CharSet=CharSet.Unicode)] static extern int "
    "GetWindowText(IntPtr h, System.Text.StringBuilder s, int n); "
    "[DllImport(\"user32.dll\", CharSet=CharSet.Unicode)] static extern int "
    "GetWindowTextLength(IntPtr h); "
    # the whole title: a fixed buffer cut long ones, and two tabs sharing their first
    # 511 characters passed the exact-title check for each other. A read that fills
    # the buffer may be cut (the title grew after it was measured): read again with
    # more room, and give "" (no title, which matches nothing) if it keeps growing.
    "public static string Title(IntPtr h) { int n = GetWindowTextLength(h) + 2; "
    "for (int i = 0; i < 4; i++) { var s = new System.Text.StringBuilder(n); "
    "if (GetWindowText(h, s, n) < n - 1) return s.ToString(); n = n * 2; } "
    "return String.Empty; } "
    "public static bool Match(string t, string w) { return t.Length > 0 && "
    "(t.Equals(w, StringComparison.OrdinalIgnoreCase) || "
    "t.StartsWith(w, StringComparison.OrdinalIgnoreCase) || "
    "t.EndsWith(w, StringComparison.OrdinalIgnoreCase)); } "
    "public static string[] Titles() { "
    "var r = new System.Collections.Generic.List<string>(); "
    "EnumWindows((h, l) => { if (IsWindowVisible(h)) { var t = Title(h); "
    "if (t.Length > 0) r.Add(t); } return true; }, IntPtr.Zero); return r.ToArray(); } "
    "public static string[] Seen = new string[0]; "
    "public static IntPtr[] Find(string w) { "
    "var r = new System.Collections.Generic.List<IntPtr>(); "
    "var s = new System.Collections.Generic.List<string>(); "
    "EnumWindows((h, l) => { if (IsWindowVisible(h)) { var t = Title(h); "
    "if (Match(t, w)) { r.Add(h); s.Add(t); } } return true; }, IntPtr.Zero); "
    "Seen = s.ToArray(); return r.ToArray(); }"
)


def _helper_member() -> str:
    """``_FG_HELPER`` as a PowerShell expression with no double quote in it: the
    script goes on a command line, and under WSL that line is rebuilt by interop,
    which may not keep embedded quotes. PowerShell puts them back (``[char]34``)."""
    assert "~" not in _FG_HELPER
    return "('%s'.Replace('~', [string][char]34))" % _FG_HELPER.replace('"', "~")


def build_script(text: str, window_title: str) -> str:
    """The PowerShell one-liner that focuses the window and types ``text``+Enter."""
    keys = _escape_sendkeys(text) + "{ENTER}"
    title = _ps_string(window_title)
    # SendKeys types into whatever window is in front when it runs. AppActivate takes
    # any window whose title equals, starts with or ends with the target; Windows'
    # foreground lock can refuse to bring it forward; the user can click elsewhere
    # during the pause. So: exactly ONE visible window may match (two terminals both
    # ending in "- Windows Terminal" can't be told apart by title), its handle is
    # noted with its full title, and keys are typed only if that very window is in
    # front right before AND shows that very title: tabs of one terminal window
    # share a handle, switching tabs changes only the title, and two tabs can both
    # end in "- Windows Terminal". (Two tabs with the SAME title still can't be told
    # apart.) Otherwise exit 3 (none or several) or 4 (not in front) and type nothing.
    return (
        "$ErrorActionPreference='Stop'; "
        "Add-Type -Namespace CC -Name Fg -MemberDefinition %s; "
        "$want = %s; "
        # an empty title "starts" every title: never let it pick one
        "if ($want.Length -eq 0) { [Console]::Error.WriteLine('no window title; typed nothing'); exit 3 }; "
        "$hits = @([CC.Fg]::Find($want)); "
        "if ($hits.Count -eq 0) { [Console]::Error.WriteLine('window not found: ' + $want); exit 3 }; "
        "if ($hits.Count -gt 1) { [Console]::Error.WriteLine([string]$hits.Count + "
        "' windows match ' + $want + '; typed nothing'); exit 3 }; "
        "$seen = [CC.Fg]::Seen[0]; "
        "$w = New-Object -ComObject WScript.Shell; "
        "if (-not $w.AppActivate($want)) { [Console]::Error.WriteLine('window not found: ' + $want); exit 3 }; "
        "Start-Sleep -Milliseconds 250; "
        "$fg = [CC.Fg]::GetForegroundWindow(); "
        # (Seen holds only titles that matched, so the Match term is a redundant
        # second line, not the check: that is the exact title.)
        "if ($fg -ne $hits[0] -or [CC.Fg]::Title($fg) -cne $seen "
        "-or -not [CC.Fg]::Match($seen, $want)) "
        "{ [Console]::Error.WriteLine('the target window is not in front; typed nothing'); exit 4 }; "
        "$w.SendKeys(%s)"
        % (_helper_member(), title, _ps_string(keys))
    )


def _powershell_bin() -> str:
    # native Windows: powershell.exe / pwsh; WSL: powershell.exe via interop
    for name in ("powershell.exe", "pwsh", "powershell"):
        found = shutil.which(name)
        if found:
            return found
    return "powershell.exe"


def send_keystroke(text: str, *, window_title: str = DEFAULT_WINDOW_TITLE,
                   dry_run: bool = False, timeout: float = 30.0) -> list:
    """Type ``text`` (plus Enter) into the window whose title contains
    ``window_title``. Returns a one-element description list."""
    label = "keystroke %r -> window %r" % (text, window_title)
    if dry_run:
        return [label]
    script = build_script(text, window_title)
    try:
        proc = subprocess.run(
            [_powershell_bin(), "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,  # don't inherit the GUI's std handle (WinError 6 after a fire)
            **osenv.no_window_kwargs(),
        )
    except FileNotFoundError as e:
        raise RuntimeError("powershell not found: %s" % e) from e
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("powershell SendKeys timed out after %ss" % timeout) from e
    except OSError as e:
        raise RuntimeError("failed to run powershell: %s" % e) from e
    if proc.returncode != 0:
        raise RuntimeError("SendKeys failed (%d): %s" % (proc.returncode, (proc.stderr or "").strip()))
    return [label]


# --- Claude instance listing (the GUI's "Claude instances" panel on Windows) ---
#
# The macOS panel lists iTerm2 *sessions* running Claude; the honest Windows
# analogue lists the running Claude Code *processes*. Claude Code runs either as
# the native ``claude.exe`` or as the npm node CLI (its command line names the
# ``claude-code`` package); the claude-continue app itself is never one of these,
# so it can't list itself. There's no Windows equivalent of iTerm2's per-session
# "is processing" flag, so instances are listed without a working/idle marker.
#
# Not every claude process is a terminal session, though. The same binary also
# runs as Chrome's native-messaging host (``claude.exe --chrome-native-host``, a
# background helper Chrome spawns with its stdio on named pipes) and as headless
# one-shots / Agent-SDK workers (``claude -p`` / ``--print``) that some OTHER app
# owns. None of those is a paused terminal waiting for "continue" — listing them
# double-counts the panel and makes continue-all write into a console the user
# never sees (observed live: a fire injecting `continue` into the Chrome host,
# read by the user as "my other terminal got flagged"). parse_instances
# classifies each row by its real argv and keeps only terminal sessions.


class Instance(NamedTuple):
    """One logical Claude terminal session: process name (sans ``.exe``), pid,
    and — when readable — the session's working directory ('' when unknown).
    Indexable like the historical ``(name, pid)`` tuples; consumers accept both
    shapes so pre-``cwd`` callers/tests stay valid."""
    name: str
    pid: str
    cwd: str = ""
    # Creation time (FILETIME) the lister saw, or None. Carried with the instance so
    # the injection checks the pid still names THIS process (see continue_instances).
    started: Optional[int] = None

# "<pid>\t<ppid>\t<ctime>\t<name>\t<cmdline>" per Claude Code process: the native ``claude.exe``,
# or a ``node.exe`` whose command line references the scoped package path
# ``@anthropic-ai/claude-code`` (its node_modules entry, e.g.
# ...\node_modules\@anthropic-ai\claude-code\cli.js). Anchoring to the scoped
# path — not a bare "claude-code" substring — avoids writing `continue` into an
# unrelated node process (e.g. "claude-coder", or a shell that merely mentions
# the name). Residual: `npm install @anthropic-ai/claude-code` itself would also
# match while installing — acceptable since continue-all is opt-in. CommandLine
# reads need no elevation for the user's own processes; reachable from WSL via
# interop. The Python "[\\\\/]" below emits the PowerShell regex "[\\/]" (\ or /).
#
# It also emits ParentProcessId and CreationDate (as a comparable UTC FILETIME) so
# parse_instances can fold a launcher's worker child onto it: the native
# ``claude.exe`` is a shim — ``claude --continue`` resolves the session then
# re-execs ``claude --resume <uuid>`` as a CHILD that SHARES the launcher's console
# (verified via GetConsoleProcessList). Listing both double-counts one session and
# would make continue-all inject "continue" into the one console twice. CreationDate
# guards against PID recycling: Win32_Process reports the *creating* pid and never
# clears it, and Windows reuses pids, so a dead parent's pid can later belong to an
# UNRELATED live Claude — but a real parent is created no later than its child, so
# the fold only fires when parent CreationDate <= child CreationDate (see
# parse_instances). The ``$(if ...)`` leaves the field empty — never throws — for a
# process whose CreationDate is unreadable, and an empty time is never folded.
#
# The server-side ``-Filter`` narrows to the two image names in WQL so each GUI poll
# marshals a handful of processes instead of the whole process table; the node
# CommandLine match stays client-side in Where-Object (WQL has no regex).
#
# The last column is the raw CommandLine, so parse_instances can tell a terminal
# session from a helper (--chrome-native-host) or a headless one-shot (-p /
# --print) by its REAL argv. Embedded whitespace is flattened to plain spaces
# server-side — ``\s`` (not just CR/LF/TAB) because Python's splitlines() also
# breaks on VT/FF/FS-class controls and (under UTF-8 stdio) NEL/U+2028/U+2029,
# and a row split there truncates the command line mid-argument, which could
# false-classify a live session. Flattening swaps one argv whitespace separator
# for another, so it can't move the exact-token flags the classifier looks for
# in or out of an argument (and the parser below treats space and tab alike).
_INSTANCES_SCRIPT = (
    "Get-CimInstance Win32_Process -Filter \"Name='claude.exe' OR Name='node.exe'\" | "
    "Where-Object { $_.Name -eq 'claude.exe' -or "
    "($_.Name -eq 'node.exe' -and $_.CommandLine -match '@anthropic-ai[\\\\/]claude-code') } | "
    "ForEach-Object { \"$($_.ProcessId)`t$($_.ParentProcessId)`t"
    "$(if ($_.CreationDate) { $_.CreationDate.ToFileTimeUtc() })`t$($_.Name)`t"
    "$($_.CommandLine -replace '\\s', ' ')\" }"
)


# Exact argv tokens that mark a claude process as something other than an
# interactive terminal session. `--chrome-native-host` is the Chrome extension's
# native-messaging helper (no terminal at all); `-p` / `--print` is headless
# one-shot / Agent-SDK mode — a claude some OTHER program owns and reads, where
# an injected "continue" would land in that program's console, not a paused
# session. A prior substring-regex attempt at this was rejected (prompt text can
# contain "-p"); matching whole argv tokens from a real command-line parse is
# what makes it safe — a prompt is ONE token, quotes and all, and can never
# equal a bare flag. Accepted residual: a value-taking flag whose VALUE is
# literally one of these tokens (e.g. `--append-system-prompt --print`) is still
# classified headless — avoiding that would mean modeling claude's whole flag
# table, and passing a bare flag token as a value is self-inflicted.
_NON_SESSION_ARGS = ("--chrome-native-host", "-p", "--print")


def _argv_from_cmdline(cmdline: str) -> list:
    """Split a Windows command line into argv the way the modern (post-2008 /
    UCRT) C runtime does — i.e. what claude.exe and node actually receive: the
    program-name token ends at the closing quote or first whitespace (no escape
    processing); after it, 2n backslashes before a quote collapse to n, 2n+1
    escape the quote, and ``""`` inside quotes emits a literal quote and STAYS
    in quotes. (shell32's CommandLineToArgvW still implements the older exit-
    quotes rule for ``""`` — it is not the relevant oracle here.) Pure, so
    classification is testable on any platform. Divergence on pathological
    input is acceptable — the caller treats any surprise as "keep the
    session"."""
    s = (cmdline or "").strip()
    if not s:
        return []
    if s[0] == '"':
        end = s.find('"', 1)
        end = len(s) if end == -1 else end
        argv, i = [s[1:end]], end + 1
    else:
        cuts = [c for c in (s.find(" "), s.find("\t")) if c != -1]
        end = min(cuts) if cuts else len(s)
        argv, i = [s[:end]], end
    cur: list = []
    in_quotes = started = False
    while i < len(s):
        c = s[i]
        if c == "\\":
            n = 0
            while i < len(s) and s[i] == "\\":
                n, i = n + 1, i + 1
            if i < len(s) and s[i] == '"':
                cur.append("\\" * (n // 2))
                if n % 2:  # odd: the quote is escaped -> literal
                    cur.append('"')
                    i += 1
                # even: leave the quote for the branch below (it toggles)
            else:
                cur.append("\\" * n)
            started = True
        elif c == '"':
            if in_quotes and i + 1 < len(s) and s[i + 1] == '"':
                cur.append('"')  # "" inside quotes = one literal quote
                i += 2
            else:
                in_quotes = not in_quotes
                i += 1
            started = True
        elif c in " \t" and not in_quotes:
            if started:
                argv.append("".join(cur))
                cur, started = [], False
            i += 1
        else:
            cur.append(c)
            started = True
            i += 1
    if started:
        argv.append("".join(cur))
    return argv


def _is_terminal_session(cmdline: str) -> bool:
    """False only when the command line PROVES this claude process is not an
    interactive terminal session (see ``_NON_SESSION_ARGS``). Biased toward
    keeping: no command line (legacy rows, unreadable) or any parse surprise
    means True — a wrongly-dropped row is a session silently never resumed (the
    cardinal sin here), while a wrongly-kept one costs at most a stray keystroke
    into a console. argv[0] (the program path) is never a flag, so it's skipped,
    and the scan stops at a bare ``--``: everything after it is positional
    prompt text (so ``claude -- -p`` is an interactive session whose prompt is
    "-p" and is kept; a real print-mode ``-p`` always precedes any ``--``)."""
    if not (cmdline or "").strip():
        return True
    argv = _argv_from_cmdline(cmdline)
    if argv and _is_desktop_app(argv[0]):
        return False
    for tok in argv[1:]:
        if tok == "--":
            return True
        if tok in _NON_SESSION_ARGS or tok.startswith("--type="):
            return False
    return True


# Where the Claude DESKTOP app (Electron) lives. Its executable is also named
# claude.exe, so the image name alone listed it as a terminal session; started
# through Windows app activation its working directory is C:\Windows\system32,
# which is how it showed up as "claude · system32". It has no console, so a
# continue could never land there: every fire logged a failure for it, and with it
# as the only row a fire raised and was retried every two minutes. Its helper
# processes carry Electron's --type=<role> flag, which no Claude Code CLI uses.
_DESKTOP_APP_DIRS = ("\\windowsapps\\claude_", "\\anthropicclaude\\")


def _is_desktop_app(program: str) -> bool:
    path = (program or "").replace("/", "\\").lower()
    return any(marker in path for marker in _DESKTOP_APP_DIRS)


def build_instances_script() -> str:
    return _INSTANCES_SCRIPT


def _clean_name(name: str) -> str:
    name = (name or "").strip()
    return name[:-4] if name.lower().endswith(".exe") else name


def parse_instances(stdout: str) -> list:
    """Parse the lister output into ``[Instance]`` — one entry per *logical*
    Claude terminal session, name without the ``.exe`` suffix (e.g. "claude").
    Order-stable. ``cwd`` is always '' here — the command-line protocol can't
    carry it; ``list_claude_instances`` fills it in from the live process.

    Each line is ``"<pid>\\t<ppid>\\t<ctime>\\t<name>\\t<cmdline>"`` where ``ctime``
    is the creation time as a comparable UTC FILETIME (possibly empty) and
    ``cmdline`` is the process's command line (CR/LF/TAB flattened server-side).
    Shorter legacy rows are still accepted — without a cmdline the row is never
    classified away, and without a ctime never folded (see below) — so this stays
    drop-in for callers/tests that predate the columns.

    **Kind classification.** A row whose argv shows it is not a terminal session
    (``_is_terminal_session``: Chrome's ``--chrome-native-host`` helper, headless
    ``-p``/``--print`` one-shots and SDK workers) is dropped — those consoles
    belong to Chrome or to whatever app spawned the worker, so "continue" written
    there lands in a console no user is looking at, and the panel row shows a
    "terminal" that doesn't exist. Matching is whole-argv-token only, biased
    toward keeping (see the docstrings above).

    **Launcher/worker fold.** The native ``claude.exe`` is a shim — a ``claude
    --continue`` resolves the session then re-execs ``claude --resume <uuid>`` as a
    CHILD that shares the launcher's console (proven via GetConsoleProcessList).
    Listing both shows one session as two panel rows AND makes continue-all write
    "continue" into that single console twice. So a process whose PARENT is also a
    matched Claude process is folded onto the parent and dropped — leaving one row
    for the pair, which keeps the panel and the action in agreement and the
    keystroke single. Deduped by pid first; the fold is a second pass so listing
    order (child before parent) doesn't matter.

    The fold is gated on creation time to stay correct under PID recycling: a dead
    parent's pid can later belong to an UNRELATED live Claude, making a separate
    session look like a worker. A real parent is created no later than its child, so
    we fold only when the matched parent's ctime <= the child's; a recycled "parent"
    is newer and the child is kept. When either time is unknown the row is kept —
    never drop a live session on a guess.

    Residuals (both safe-direction — at worst a transient duplicate keystroke or a
    one-cycle miss that the next poll heals, never a permanently dropped session):
    a Claude that deliberately spawns another Claude in its OWN new console would
    still be folded (same pid topology, parent older), but Claude Code sessions are
    launched by shells (an unmatched parent), not by other Claudes, so in practice
    nothing real is lost; and the fold keeps the launcher, betting it outlives its
    worker — if it instead exits between this listing and the fire, that session is
    skipped for one cycle and resumes on the next poll."""
    rows, seen = [], set()  # rows: (pid, ppid, ctime, name) in listing order
    # Rows are delimited by newlines only. splitlines() would also break on
    # VT/FF/FS-class controls (and NEL/U+2028/U+2029 under UTF-8 stdio), which
    # the lister's whitespace-flattening should have removed — but a truncated
    # command line mid-argument could false-classify a live session, so never
    # give a stray control character the power to split a row here either.
    for ln in (stdout or "").split("\n"):
        ln = ln.rstrip("\r")  # tolerate raw CRLF from an injected runner
        if "\t" not in ln:
            continue
        parts = ln.split("\t")
        if len(parts) >= 5:
            pid, ppid, ctime, name = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3]
            # 5th column: the command line. The lister flattened embedded tabs, so
            # normally this is one part; re-joining any tail keeps a hand-built row
            # with a raw tab faithful. Not a terminal session -> not listed.
            if not _is_terminal_session("\t".join(parts[4:])):
                continue
        elif len(parts) == 4:
            pid, ppid, ctime, name = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3]
        elif len(parts) == 3:
            pid, ppid, ctime, name = parts[0].strip(), parts[1].strip(), "", parts[2]
        else:
            pid, ppid, ctime, name = parts[0].strip(), "", "", parts[1]
        if not pid.isdigit() or pid in seen:
            continue
        seen.add(pid)
        rows.append((pid, ppid, ctime, name))
    def _ft(s):  # a FILETIME field -> int, or None when empty/non-numeric (kept)
        try:
            return int(s)
        except (TypeError, ValueError):  # incl. isdigit-True Unicode digits int() rejects
            return None

    ct_by_pid = {pid: _ft(ctime) for pid, _ppid, ctime, _name in rows}
    out = []
    for pid, ppid, ctime, name in rows:
        parent_ct, child_ct = ct_by_pid.get(ppid), _ft(ctime)
        # Fold a worker child onto its launcher only when the matched parent is the
        # real one — created no later than the child. A recycled/stale ppid points
        # at a newer process and fails this, so the child (a live session) is kept;
        # an unknown time on either side also keeps the row (never fold on a guess).
        if parent_ct is not None and child_ct is not None and parent_ct <= child_ct:
            continue
        out.append(Instance(_clean_name(name), pid, started=child_ct))
    return out


# WMI reports a creation time truncated to the microsecond; GetProcessTimes gives
# it to 100 ns. Measured on Windows 11 the two differ by under ten units, so two
# microseconds tells the same process from one created later with its pid.
_START_TOLERANCE = 20  # FILETIME units (100 ns)


def still_the_listed_process(pid, listed_start) -> bool:
    """False only when ``pid`` now belongs to a process created at another time than
    ``listed_start``, the time the lister saw for it. Unknown on either side keeps
    it (an elevated session can refuse the query), so this can only ever skip a
    send, never add one."""
    if listed_start is None:
        return True
    return _same_start(listed_start, osenv.process_start_time(int(pid)))


def _same_start(listed, now) -> bool:
    if listed is None or now is None:
        return True
    return abs(now - listed) <= _START_TOLERANCE


def list_claude_instances(*, timeout: float = 30.0, run=None, cwd_fn=None) -> list:
    """Return ``[Instance]`` for running Claude Code terminal sessions (native
    ``claude.exe`` or the npm node CLI), excluding the claude-continue app and
    non-terminal claude processes (see ``parse_instances``). Each instance's
    ``cwd`` is filled in best-effort so the panel can say WHICH terminal each row
    is ("claude · HRManager") and skip-dirs can match — '' when unreadable, which
    only ever degrades to the old anonymous row. ``run`` runs the PowerShell
    lister and returns its stdout; ``cwd_fn`` maps a pid to its working directory
    — both injectable so the panel is testable without a real shell/process."""
    run = run or _run_instances
    instances = parse_instances(run(timeout))
    if cwd_fn is None:
        cwd_fn = _cwd_of_pid if osenv.is_windows() else None
    if cwd_fn is None:
        return instances
    out = []
    for inst in instances:
        try:
            cwd = cwd_fn(inst.pid) or ""
        except Exception:  # noqa: BLE001 - cwd is best-effort garnish, never fatal
            cwd = ""
        out.append(inst._replace(cwd=cwd))
    return out


def _run_instances(timeout: float) -> str:
    try:
        proc = subprocess.run(
            [_powershell_bin(), "-NoProfile", "-NonInteractive", "-Command", build_instances_script()],
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,  # don't inherit the GUI's std handle (WinError 6 after a fire)
            **osenv.no_window_kwargs(),  # no console-window flash from the GUI poll
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError("failed to list Claude instances: %s" % e) from e
    if proc.returncode != 0:
        raise RuntimeError("instance list failed (%d): %s" % (proc.returncode, (proc.stderr or "").strip()))
    return proc.stdout


def _cwd_of_pid(pid) -> str:
    """Best-effort current directory of another process, '' on any failure.

    Windows has no supported API for another process's cwd; the standard trick
    (what Process Explorer does) is reading it out of the target's PEB:
    NtQueryInformationProcess gives the PEB address, and
    PEB->ProcessParameters->CurrentDirectory is a UNICODE_STRING in the target's
    memory. Offsets below are the stable, documented x64 layout (ProcessParameters
    at PEB+0x20, CurrentDirectory at +0x38), so a non-64-bit build skips rather
    than misread. Needs only PROCESS_QUERY_INFORMATION|PROCESS_VM_READ, which the
    user has on their own processes. Purely a read — unlike AttachConsole this
    never touches our console or the target. ctypes is imported lazily so the
    module still imports on other platforms (where this is never called)."""
    import ctypes
    from ctypes import wintypes

    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return ""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return ""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    ntdll = ctypes.WinDLL("ntdll")  # type: ignore[attr-defined]

    class _ProcBasicInfo(ctypes.Structure):
        _fields_ = [("Reserved1", ctypes.c_void_p), ("PebBaseAddress", ctypes.c_void_p),
                    ("Reserved2", ctypes.c_void_p * 2), ("UniqueProcessId", ctypes.c_void_p),
                    ("Reserved3", ctypes.c_void_p)]

    k32.OpenProcess.restype = wintypes.HANDLE  # pointer-sized, like CreateFileW above
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.LPVOID,
                                      ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
    handle = k32.OpenProcess(0x0410, False, pid)  # QUERY_INFORMATION | VM_READ
    if not handle:
        return ""
    try:
        def read(addr, size):
            buf = ctypes.create_string_buffer(size)
            got = ctypes.c_size_t(0)
            ok = k32.ReadProcessMemory(wintypes.HANDLE(handle), ctypes.c_void_p(addr),
                                       buf, size, ctypes.byref(got))
            return buf.raw if ok and got.value == size else None

        pbi = _ProcBasicInfo()
        status = ntdll.NtQueryInformationProcess(wintypes.HANDLE(handle), 0,  # ProcessBasicInformation
                                                 ctypes.byref(pbi), ctypes.sizeof(pbi), None)
        if status != 0 or not pbi.PebBaseAddress:
            return ""
        raw = read(int(pbi.PebBaseAddress) + 0x20, 8)  # PEB->ProcessParameters
        if raw is None:
            return ""
        params = int.from_bytes(raw, "little")
        raw = read(params + 0x38, 16)  # CurrentDirectory: UNICODE_STRING {Len, Max, pad, Buffer}
        if raw is None:
            return ""
        length = int.from_bytes(raw[0:2], "little")
        buffer = int.from_bytes(raw[8:16], "little")
        if not buffer or not 0 < length <= 0x8000:  # MAX_PATH-ish sanity bound
            return ""
        raw = read(buffer, length)
        if raw is None:
            return ""
        return raw.decode("utf-16-le", "replace")
    finally:
        k32.CloseHandle(wintypes.HANDLE(handle))


def dir_label(cwd: str) -> str:
    """Short display name for a session's working directory — the final path
    component (e.g. "HRManager"), '' when unknown. ntpath (not os.path) so
    Windows paths are handled identically on the Linux CI. Pure."""
    if not (cwd or "").strip():
        return ""
    norm = ntpath.normpath(cwd.strip())
    return ntpath.basename(norm) or norm  # a drive root ("C:\\") has no basename


def dir_skipped(cwd: str, skip_dirs) -> bool:
    """True when a session working in ``cwd`` is excluded by the user's
    ``skip_dirs``. An entry containing a path separator (or drive colon) matches
    that directory itself or anything under it; a bare entry matches the folder
    NAME, so "HRManager" excludes ``D:\\...\\HRManager`` without typing the full
    path. A bare drive ("D:" or "D:\\") deliberately matches the whole drive, and
    a drive-relative entry ("D:proj") reads as the absolute "D:\\proj" — a
    session's cwd is always fully qualified, so taken literally those shapes
    would silently match everything or nothing. Case-insensitive throughout
    (Windows paths). An unknown cwd ('') never matches — a session we can't
    identify keeps being resumed rather than silently dropped. Pure (ntpath),
    so testable on any platform."""
    if isinstance(skip_dirs, str):  # a bare string must never char-iterate
        skip_dirs = [skip_dirs]
    if not (cwd or "").strip() or not skip_dirs:
        return False
    norm = ntpath.normcase(ntpath.normpath(cwd.strip()))
    base = ntpath.basename(norm)
    for entry in skip_dirs:
        e = str(entry or "").strip()
        if not e:
            continue
        if "\\" in e or "/" in e or ":" in e:
            if len(e) >= 2 and e[1] == ":" and e[0].isalpha():
                # "D:" is the whole drive; "D:proj" means "D:\proj" (see docstring)
                e = e[:2] + "\\" + e[2:].lstrip("\\/")
            en = ntpath.normcase(ntpath.normpath(e))
            if en == "\\":
                continue  # a lone separator would prefix-match every UNC path
            if norm == en or norm.startswith(en.rstrip("\\") + "\\"):
                return True
        elif ntpath.normcase(e) == base:
            return True
    return False


# --- Window-title listing (used by the doctor to vet the keystroke target) ---
#
# send_keystroke types only when exactly one visible window's title equals, starts
# with or ends with --window-title (see build_script). The doctor lists the same
# windows with the same helper, so it can tell the user honestly whether a fire
# would find none, one or several. Windows Terminal's title is the active tab's
# title, so a bare "Windows Terminal" target often finds none, or several. Listing
# activates nothing and steals no focus.

def build_window_titles_script() -> str:
    """Every visible top-level window's title, one per line — the same windows the
    SendKeys script's ``Find`` looks through (it types only when exactly one
    matches), so the doctor counts what a fire will count. It used to list each
    process's main window only, which shows two Windows Terminal windows as one."""
    # UTF-8 out, read as UTF-8 below: the console code page can't carry every title,
    # and one undecodable title used to make the doctor skip the check silently.
    return ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "Add-Type -Namespace CC -Name Fg -MemberDefinition %s; "
            "[CC.Fg]::Titles() | ForEach-Object { $_ }" % _helper_member())


def parse_window_titles(stdout: str) -> list:
    """Parse the lister output into the non-empty window titles, in order and as
    they are (spaces kept, as the SendKeys script compares them). Repeats are kept:
    two windows with one title are two windows, and SendKeys refuses to guess."""
    return [ln for ln in (stdout or "").splitlines() if ln]


def count_matching_windows(target: str, titles) -> int:
    """How many of ``titles`` the SendKeys script's ``Match`` takes for ``target``:
    equal, starting with or ending with it, ignoring case, nothing trimmed. The
    script types only when this is exactly one."""
    # The script refuses an empty target outright (it would "start" every title).
    if not target:
        return 0
    want = _ordinal_upper(target)
    return sum(1 for title in titles if title and (
        _ordinal_upper(title).startswith(want) or _ordinal_upper(title).endswith(want)))


def _ordinal_upper(text: str) -> str:
    """Upper-case one character at a time, as .NET's OrdinalIgnoreCase compares:
    a character whose upper case is longer ("ß" -> "SS") stays as it is, so
    "Straße" does not match "STRASSE" here, nor in the SendKeys script."""
    return "".join(c.upper() if len(c.upper()) == 1 else c for c in text)


def list_window_titles(*, timeout: float = 30.0, run=None) -> list:
    """Return the titles of all top-level windows that have a visible title.
    ``run`` runs the PowerShell lister and returns its stdout — injectable so the
    doctor check is testable without a real shell."""
    run = run or _run_window_titles
    return parse_window_titles(run(timeout))


def _run_window_titles(timeout: float) -> str:
    try:
        proc = subprocess.run(
            [_powershell_bin(), "-NoProfile", "-NonInteractive", "-Command", build_window_titles_script()],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,  # don't inherit the GUI's std handle (WinError 6 after a fire)
            **osenv.no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError("failed to list window titles: %s" % e) from e
    if proc.returncode != 0:
        raise RuntimeError("window-title list failed (%d): %s" % (proc.returncode, (proc.stderr or "").strip()))
    return proc.stdout


# --- Continue EVERY Claude session via console-input injection (the reliable path) ---
#
# Resuming more than one Claude session in a single terminal is the hard part on
# Windows: sessions multiplexed as tabs OR split panes in one Windows Terminal
# window can't be reached by SendKeys (it only hits the focused tab/pane, and
# there's no API to type into a background one). The reliable mechanism is to
# bypass the window entirely and write to each process's CONSOLE INPUT directly:
# AttachConsole(pid) attaches us to that Claude's (pseudo)console, then
# WriteConsoleInput injects "continue<Enter>" straight into its input buffer.
# This targets each session by PID — no focus, no tab/pane cycling, no window
# title — and works for split panes, tabs, separate windows, and even an
# unfocused/background terminal. (Verified against Windows Terminal's ConPTY in
# both cooked and raw input modes.)

_ATTACH_PARENT_PROCESS = 0xFFFFFFFF  # AttachConsole(-1): reattach to our own console
# STD_INPUT/OUTPUT/ERROR_HANDLE — the (DWORD)-10/-11/-12 selectors for Get/SetStdHandle.
_STD_HANDLES = (0xFFFFFFF6, 0xFFFFFFF5, 0xFFFFFFF4)
_KEY_EVENT = 0x0001
_VK_RETURN = 0x0D


def _utf16_units(text: str) -> list:
    """Split ``text`` into UTF-16 code units (each a 1-character string). A console
    INPUT_RECORD's ``UnicodeChar`` is a single UTF-16 code unit, so a non-BMP char
    (e.g. an emoji in a customized resume text) must be sent as its two surrogate
    halves — assigning the whole char to a WCHAR would raise TypeError. Pure, so
    it's testable without ctypes / Windows."""
    raw = text.encode("utf-16-le")
    return [raw[i:i + 2].decode("utf-16-le", "surrogatepass") for i in range(0, len(raw), 2)]


def _inject_one(pid, text: str) -> None:
    """Write ``text`` to process ``pid``'s console input via AttachConsole +
    WriteConsoleInput. Raises RuntimeError if the process can't be attached (it
    exited, or denies access). Restores our own console afterward so a CLI caller
    keeps its stdout. Windows-only — ctypes is imported lazily so this module
    still imports on other platforms (where it's never called)."""
    import ctypes
    from ctypes import wintypes

    class _UChar(ctypes.Union):
        _fields_ = [("UnicodeChar", wintypes.WCHAR), ("AsciiChar", ctypes.c_char)]

    class _KeyEvent(ctypes.Structure):
        _fields_ = [("bKeyDown", wintypes.BOOL), ("wRepeatCount", wintypes.WORD),
                    ("wVirtualKeyCode", wintypes.WORD), ("wVirtualScanCode", wintypes.WORD),
                    ("uChar", _UChar), ("dwControlKeyState", wintypes.DWORD)]

    class _InputRecord(ctypes.Structure):
        class _Ev(ctypes.Union):
            _fields_ = [("KeyEvent", _KeyEvent)]
        _anonymous_ = ("Event",)
        _fields_ = [("EventType", wintypes.WORD), ("Event", _Ev)]

    records = []
    for cu in _utf16_units(text):  # UTF-16 code units: non-BMP chars stay valid WCHARs
        for down in (1, 0):  # each unit needs a key-down then key-up record
            r = _InputRecord()
            r.EventType = _KEY_EVENT
            r.KeyEvent.bKeyDown = down
            r.KeyEvent.wRepeatCount = 1
            r.KeyEvent.wVirtualKeyCode = _VK_RETURN if cu == "\r" else 0
            r.KeyEvent.uChar.UnicodeChar = cu
            records.append(r)

    # WinDLL / get_last_error are Windows-only in typeshed, so mypy (which CI runs
    # on Linux) needs the ignore — same pattern as osenv.pid_alive.
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    last_err = ctypes.get_last_error  # type: ignore[attr-defined]
    # CreateFileW returns a HANDLE (pointer-sized): pin the restype so it isn't
    # truncated to 32 bits on Win64 (the ctypes default c_int would corrupt a
    # high handle value).
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.GetStdHandle.restype = wintypes.HANDLE
    k32.GetStdHandle.argtypes = [wintypes.DWORD]
    k32.SetStdHandle.argtypes = [wintypes.DWORD, wintypes.HANDLE]
    # AttachConsole/FreeConsole REWRITE this process's std handles. A windowed GUI
    # has no console and no parent console to re-attach to, so the FreeConsole +
    # AttachConsole(-1) restore in the finally below FAILS, leaving STDIN/STDOUT/STDERR
    # pointing at the now-freed Claude console. After that the GUI's next
    # subprocess.run inherits those stale handles and CreateProcess fails with
    # "[WinError 6] The handle is invalid" — silently breaking the ccusage and
    # instance-list polls for the rest of the session once a fire has run. Snapshot the
    # handles now and put them back if the re-attach can't (a console-less GUI),
    # returning the process to its pre-fire state.
    saved_std = [k32.GetStdHandle(h) for h in _STD_HANDLES]
    k32.FreeConsole()  # a process can only be attached to one console at a time
    try:
        if not k32.AttachConsole(int(pid)):
            raise RuntimeError("could not attach to pid %s (exited?), err=%s" % (pid, last_err()))
        handle = k32.CreateFileW("CONIN$", 0xC0000000, 0x3, None, 0x3, 0, None)
        if not handle or handle == (2 ** 64 - 1):  # NULL or INVALID_HANDLE_VALUE
            raise RuntimeError("CONIN$ open failed for pid %s, err=%s" % (pid, last_err()))
        arr = (_InputRecord * len(records))(*records)
        written = wintypes.DWORD(0)
        ok = k32.WriteConsoleInputW(wintypes.HANDLE(handle), arr, len(records), ctypes.byref(written))
        k32.CloseHandle(wintypes.HANDLE(handle))
        if not ok:
            raise RuntimeError("WriteConsoleInput failed for pid %s, err=%s" % (pid, last_err()))
    finally:
        k32.FreeConsole()
        # Re-attach to the parent's console (a CLI caller) to restore its stdout. When
        # that fails — a windowed GUI launched from Explorer has no parent console —
        # the std handles are left dangling at the freed Claude console, so restore the
        # snapshot taken before the dance. Without this, every later subprocess.run in
        # the GUI dies with WinError 6 (see the snapshot comment above).
        if not k32.AttachConsole(_ATTACH_PARENT_PROCESS):
            for h, val in zip(_STD_HANDLES, saved_std):
                k32.SetStdHandle(h, val)


def continue_instances(text: str, *, instances=None, dry_run: bool = False,
                       timeout: float = 30.0, inject=None, list_fn=None, is_alive=None,
                       skip_dirs=(), same_process=None) -> list:
    """Send ``text``+Enter to EVERY running Claude session by injecting into each
    one's console input. Returns one label per session acted on.

    A session whose working directory matches ``skip_dirs`` (see ``dir_skipped``)
    is left untouched — the user's way of saying "that terminal is doing its own
    thing, don't resume it". The GUI panel renders the same match as "skipped",
    keeping the panel and the action in agreement.

    Best-effort per session: a process that exited (or denies attach) is skipped,
    so one dead session never aborts the rest. We re-check ``pid_alive`` right
    before attaching to shrink the TOCTOU window where a just-exited PID could be
    recycled and the keystroke land in an unrelated console (it can't be fully
    closed — only AttachConsole's own "must own a console" check bounds the rest).

    NOTE: unlike the iTerm2/tmux paths, this has NO skip-busy guard — Windows
    exposes no per-session "is processing" flag. So if the watch loop's verify
    retry re-fires (ccusage's reset estimate was early), a session that already
    resumed and is mid-work can receive a second `continue`. That's the platform
    tradeoff for resuming sessions that SendKeys can't reach at all.
    ``instances``/``inject``/``list_fn``/``is_alive`` are injectable for tests;
    ``instances`` may be ``Instance``s or legacy ``(name, pid)`` tuples."""
    list_fn = list_fn or list_claude_instances
    inject = inject or _inject_one
    is_alive = is_alive or osenv.pid_alive
    same_process = same_process or still_the_listed_process
    if instances is None:
        instances = list_fn(timeout=timeout)
    keys = text + "\r"
    out, failures = [], []
    for inst in instances:
        name, pid = inst[0], inst[1]
        cwd = inst[2] if len(inst) > 2 else ""
        if dir_skipped(cwd, skip_dirs):
            continue  # user-excluded project — leave that terminal alone
        where = dir_label(cwd)
        label = ("continue -> %s (pid %s, %s)" % (name, pid, where) if where
                 else "continue -> %s (pid %s)" % (name, pid))
        if dry_run:
            out.append(label)
            continue
        try:
            if not is_alive(int(pid)):
                continue  # exited between listing and now — nothing to resume, skip quietly
        except (ValueError, OSError):
            pass  # liveness check is only a narrowing optimization; fall through to inject
        try:
            if not same_process(pid, inst[3] if len(inst) > 3 else None):
                failures.append("%s: the pid now belongs to another process; skipped" % label)
                continue  # exited and its pid was reused: never type into a stranger
        except (ValueError, OSError):
            pass
        try:
            inject(pid, keys)
            out.append(label)
        except (RuntimeError, OSError) as e:  # noqa: PERF203 - per-session isolation is the point
            failures.append("%s: %s" % (label, e))
    if failures:
        if not out:
            # nothing landed at all — surface it so the caller can retry/degrade
            raise RuntimeError("; ".join(failures))
        # PARTIAL failure: some sessions resumed, some didn't. Don't silently drop the
        # rest (a failed session is left paused with no signal). Log at WARNING via the
        # project logger (the watch daemon's stdout sink; Python's last-resort stderr
        # otherwise) without aborting the successful resumes.
        from .log import get_logger
        get_logger().warning(
            "continue-all: %d of %d session(s) failed to resume: %s",
            len(failures), len(out) + len(failures), "; ".join(failures),
        )
    return out
