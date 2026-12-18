"""Self-update: check the latest GitHub release and replace the running app.

The repo is public, so the releases API and asset downloads need no auth — plain
stdlib ``urllib``. Auto-replace works for the frozen binaries (PyInstaller .app /
.exe); from source there's nothing to replace, so it points you at git.

Integrity: the GitHub API ships a per-asset SHA-256, which we verify after
download before installing. That defends the download (corruption / on-path
tampering of the bytes vs. what the API listed) — it does NOT defend a fully
compromised release/repo, which would need a detached signature checked against a
pinned key. For a personal tool the trust root is "you trust this GitHub repo".
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shlex
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass

from . import __version__, osenv

REPO = "MikkoNumminen/claude-continue"
API_URL = "https://api.github.com/repos/%s/releases/latest" % REPO
RELEASES_PAGE = "https://github.com/%s/releases/latest" % REPO

_UA = {"Accept": "application/vnd.github+json", "User-Agent": "claude-continue-updater"}
# GitHub serves release assets from these hosts (the download URL redirects).
_ALLOWED_HOSTS = {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}

# System CA bundles to fall back on when the (frozen-app) default context has
# none. A PyInstaller .app bundles its own OpenSSL whose compiled-in OPENSSLDIR
# points at the build machine, so create_default_context() can load ZERO CAs and
# every HTTPS request dies with "unable to get local issuer certificate". These
# absolute paths exist on the user's real OS regardless of the bundle.
_CA_FALLBACKS = (
    "/etc/ssl/cert.pem",                     # macOS + many *nix
    "/private/etc/ssl/cert.pem",
    "/opt/homebrew/etc/openssl@3/cert.pem",  # Homebrew (Apple silicon)
    "/usr/local/etc/openssl@3/cert.pem",     # Homebrew (Intel)
    "/etc/pki/tls/certs/ca-bundle.crt",      # RHEL/Fedora
    "/etc/ssl/certs/ca-certificates.crt",    # Debian/Ubuntu
)


def _ca_count(ctx) -> int:
    try:
        return ctx.cert_store_stats().get("x509_ca", 0)
    except Exception:  # noqa: BLE001
        return 0


def _ssl_context():
    """A verifying TLS context that still works inside the frozen .app.

    Windows pulls CAs from the system store and a from-source run finds the
    configured bundle, so the default context is fine there. Only the frozen
    macOS app tends to load zero CAs — when it does, load the OS system bundle.
    """
    ctx = ssl.create_default_context()
    # In a frozen app the bundled OpenSSL may load ZERO CAs, or a stale/partial
    # bundle missing a needed root — so when frozen, additively merge the OS
    # system bundle. load_verify_locations only ADDS trust anchors; it never
    # weakens the (still hostname- and chain-verifying) context.
    if is_frozen() or _ca_count(ctx) == 0:
        for path in _CA_FALLBACKS:
            if os.path.exists(path):
                try:
                    ctx.load_verify_locations(cafile=path)
                except (OSError, ssl.SSLError):
                    continue
                break  # one system bundle (e.g. /etc/ssl/cert.pem) is enough
    return ctx


def _open(req, timeout):
    """Default opener for check(): urlopen with the frozen-app-safe TLS context."""
    return urllib.request.urlopen(req, timeout=timeout, context=_ssl_context())


class UpdateError(Exception):
    """A self-update step failed."""


@dataclass
class UpdateInfo:
    current: str
    latest: str | None
    newer: bool
    asset_name: str | None
    asset_url: str | None
    asset_digest: str | None = None  # "sha256:<hex>"
    error: str | None = None


# --- version comparison -----------------------------------------------------

def _version_tuple(v: str):
    parts = []
    for chunk in v.strip().lstrip("vV").split("."):
        digits = ""
        for ch in chunk:
            if ch.isdigit():
                digits += ch
            else:
                break
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def is_newer(latest: str, current: str) -> bool:
    try:
        a, b = _version_tuple(latest), _version_tuple(current)
        n = max(len(a), len(b))
        a = a + (0,) * (n - len(a))  # pad so 1.0 == 1.0.0
        b = b + (0,) * (n - len(b))
        return a > b
    except Exception:  # noqa: BLE001
        return False


# --- platform asset selection -----------------------------------------------

def _matches_platform(name: str) -> bool:
    """True if `name` is THIS platform's installable build (not a sidecar)."""
    n = name.lower()
    plat = osenv.detect()
    if plat == osenv.MACOS:
        return n.endswith(".zip") and "macos" in n
    if plat in (osenv.WINDOWS, osenv.WSL):
        # Windows ships a one-dir build zipped (like macOS), NOT a single .exe: the
        # one-file exe re-unpacked python311.dll into %TEMP% on every launch, which
        # antivirus (e.g. IPVanish Threat Protection) heuristically blocked.
        return n.endswith(".zip") and "windows" in n
    return False


def asset_for_platform(assets):
    """assets: iterable of (name, url). Returns (name, url) for this platform, or (None, None)."""
    for name, url in assets:
        if _matches_platform(name):
            return name, url
    return None, None


# --- check ------------------------------------------------------------------

_TRANSIENT_HTTP = {408, 425, 429, 500, 502, 503, 504}  # worth retrying


def _is_transient(e) -> bool:
    """A retryable network blip (GitHub 5xx/429, timeout, reset, mangled TLS)."""
    if isinstance(e, urllib.error.HTTPError):
        return e.code in _TRANSIENT_HTTP
    if isinstance(e, ssl.SSLError):
        # A TLS record that fails its MAC check ("DECRYPTION_FAILED_OR_BAD_RECORD_MAC")
        # means bytes were mangled in transit — a flaky link, or a TLS-intercepting
        # security product rewriting the stream. It is per-connection and a fresh
        # connection normally succeeds, so it belongs with connection resets. The
        # release assets are ~12 MB, which is plenty of surface for one bad record.
        #
        # SSLError is an OSError but NOT a URLError or ConnectionError, so it fell
        # through every branch here and failed the update outright, with no retry,
        # while a plain reset was retried. Reported live on v0.14.0.
        #
        # Certificate verification is the deliberate exception: that failure is
        # about identity, not transport. Retrying it only delays the same answer
        # and would paper over exactly the case the check exists to catch.
        return not isinstance(e, ssl.SSLCertVerificationError)
    if isinstance(e, http.client.IncompleteRead):
        # A body cut short mid-transfer. Same category, and likelier the larger the
        # asset; not an OSError at all, so it also missed every branch below.
        return True
    # URLError wraps socket errors (timeout/DNS/reset); TimeoutError/ConnectionError too
    return isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError))


def check(*, timeout: float = 15.0, opener=_open, current: str | None = None,
          attempts: int = 3, sleep=time.sleep) -> UpdateInfo:
    """Query the latest release and report whether it's newer than us.

    Retries transient failures (GitHub 502/503/504, timeouts) a few times with a
    short backoff so a momentary blip doesn't surface as 'update check failed'.
    Never raises — any final failure is reported via UpdateInfo.error.
    """
    current = current or __version__
    req = urllib.request.Request(API_URL, headers=_UA)
    data = None
    for attempt in range(attempts):
        try:
            with opener(req, timeout=timeout) as resp:
                data = json.load(resp)
            break
        except Exception as e:  # noqa: BLE001 - reported, never raised
            if attempt < attempts - 1 and _is_transient(e):
                sleep(1.0 * (attempt + 1))  # 1s, 2s backoff
                continue
            return UpdateInfo(current, None, False, None, None, error=str(e)[:100])
    if data is None:
        # a `null` (or otherwise None-decoding) release body — the loop broke with no
        # exception but no data either. Honor "Never raises" rather than assert.
        return UpdateInfo(current, None, False, None, None, error="empty/null release response")
    # "Never raises": malformed release JSON (non-dict payload, an asset missing
    # name/url, etc.) must be reported via .error, not escape as a raw traceback. Use
    # .get() and skip incomplete assets, all under a backstop except.
    try:
        latest = data.get("tag_name")
        raw = data.get("assets", [])
        name, url = asset_for_platform(
            (a.get("name"), a.get("browser_download_url"))
            for a in raw if a.get("name") and a.get("browser_download_url")
        )
        digest = next((a.get("digest") for a in raw if a.get("name") == name), None) if name else None
        newer = is_newer(latest, current) if latest else False
    except Exception as e:  # noqa: BLE001 - honor the "never raises" contract
        return UpdateInfo(current, None, False, None, None, error=("malformed release data: %s" % e)[:100])
    return UpdateInfo(current=current, latest=latest, newer=newer,
                      asset_name=name, asset_url=url, asset_digest=digest)


# --- download + integrity ---------------------------------------------------

def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def macos_bundle_path():
    path = os.path.realpath(sys.executable)
    for _ in range(4):
        path = os.path.dirname(path)
        if path.endswith(".app"):
            return path
    return None


def _check_url(url: str) -> None:
    p = urllib.parse.urlparse(url)
    if p.scheme != "https" or p.netloc not in _ALLOWED_HOSTS:
        raise UpdateError("refusing to download from untrusted URL: %s" % url)


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_digest(path: str, digest: str | None) -> None:
    if not digest:
        raise UpdateError("release asset has no checksum to verify against")
    algo, _, expected = digest.partition(":")
    if algo != "sha256" or not expected:
        raise UpdateError("unsupported asset digest: %s" % digest)
    actual = _sha256(path)
    if actual.lower() != expected.lower():
        raise UpdateError("checksum mismatch (expected %s…, got %s…)" % (expected[:12], actual[:12]))


def _download(url: str, dest: str, timeout: float, *, attempts: int = 3, sleep=time.sleep,
              digest: str | None = None) -> None:
    """Fetch ``url`` to ``dest``, retrying transient failures (GitHub 5xx/429,
    timeouts) with the same short backoff as ``check()``. The release CDN can
    504 for a moment right after an asset is published (observed live on
    v0.13.0: an instant 504, then a clean 200 seconds later), and check()
    retrying while the actual download didn't meant one blip still failed the
    whole update. Each attempt reopens ``dest`` with "wb", so a partial body
    from a failed try never survives into the checksum step.

    ``digest`` is verified INSIDE the loop. A body that arrives complete but wrong
    is the same corrupted-transfer failure as one that dies mid-stream — it just
    announces itself one layer later — so it earns the same retry. Checking it
    outside meant a single mangled byte failed the whole update while a dropped
    connection got three tries. This cannot weaken the integrity guarantee: the
    file is still only accepted when a hash matches, and a mismatch that persists
    across every attempt still raises.
    """
    _check_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": _UA["User-Agent"]})
    for attempt in range(attempts):
        try:
            with _open_download(req, timeout) as resp:
                # Each redirect hop is checked before it is followed (_CheckedRedirects);
                # the final URL is checked again before a byte of the body is taken.
                _check_url(_final_url(resp, url))
                with open(dest, "wb") as out:
                    shutil.copyfileobj(resp, out)
            if digest is not None:
                _verify_digest(dest, digest)
            return
        except Exception as e:  # noqa: BLE001 - non-transient (or final) failures re-raise
            if attempt < attempts - 1 and (_is_transient(e) or _is_corrupt_body(e)):
                sleep(1.0 * (attempt + 1))  # 1s, 2s — matches check()
                continue
            raise


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to a host on the allowlist. urllib's own handler goes
    to any http/https/ftp host, so a hop through somewhere else was requested
    before anything could look at it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(urllib.parse.urljoin(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_download(req, timeout):
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_ssl_context()), _CheckedRedirects())
    return opener.open(req, timeout=timeout)


def _final_url(resp, requested: str) -> str:
    """The URL a response was served from after any redirects."""
    geturl = getattr(resp, "geturl", None)
    final = geturl() if callable(geturl) else None
    return final if isinstance(final, str) and final else requested


def _is_corrupt_body(e) -> bool:
    """A downloaded file that failed its checksum — worth one more fetch."""
    return isinstance(e, UpdateError) and str(e).startswith("checksum mismatch")


def tls_transport_hint(e) -> str:
    """Extra guidance for a TLS failure that survived every retry, '' otherwise.

    A bad record MAC that repeats is almost never the network — it is something
    re-encrypting the stream, i.e. an antivirus or VPN doing TLS inspection (this
    project has already been bitten by IPVanish Threat Protection on the Windows
    build). Without this the user is left with `_ssl.c:2580` and no idea what to
    do, in the one component they cannot fix by updating. Pure, so the wording is
    testable.
    """
    if not isinstance(e, ssl.SSLError) or isinstance(e, ssl.SSLCertVerificationError):
        return ""
    return ("the download kept arriving corrupted — this is usually antivirus or a "
            "VPN inspecting HTTPS traffic. Pause that and try again, or download "
            "the release manually from " + RELEASES_PAGE)


# --- apply ------------------------------------------------------------------

def apply_update(info: UpdateInfo, *, timeout: float = 180.0, relaunch: bool = True,
                 bundle_override: str | None = None) -> str:
    """Download (+ verify checksum) the asset and replace the running app.

    Raises UpdateError on any problem; the old app keeps running. NOTE the
    platform asymmetry: on macOS the swap happens synchronously here, so a clean
    return means the new bundle is installed. On Windows the running build's files
    (the exe + the loaded ``_internal\\python311.dll`` etc.) are locked and CANNOT
    be swapped in-process, so the swap runs in a detached helper AFTER this process
    exits — a clean return there only means the helper was *spawned*, not that the
    swap succeeded. A pending stamp (see _apply_windows_dir) lets
    cleanup_stale_update detect a silently-failed swap on the next launch.
    """
    if not info.asset_url or not info.asset_name:
        raise UpdateError("no downloadable build for this platform")
    if not is_frozen():
        raise UpdateError("running from source — update with `git pull` (or pip), not the button")

    plat = osenv.detect()
    preflight()
    tmp = tempfile.mkdtemp(prefix="cc-update-")
    # Use a self-chosen filename, never the (attacker-influenceable) asset name,
    # so it can't traverse paths or inject into the Windows helper script. Both
    # platforms now ship a .zip (macOS .app / Windows one-dir folder).
    dest = os.path.join(tmp, "claude-continue-update.zip")
    try:
        # The digest goes IN so a body that arrives complete but corrupted is
        # retried like any other bad transfer instead of failing outright...
        _download(info.asset_url, dest, timeout, digest=info.asset_digest)
        # ...and is re-checked HERE, which is the authoritative gate. _download
        # treats digest=None as "no verification requested", which is right for a
        # direct caller and catastrophic as the only check: a release whose API
        # entry carries no digest would install unverified instead of being
        # refused. This line is what makes "never install what we could not verify"
        # true regardless of what _download was asked to do.
        _verify_digest(dest, info.asset_digest)
    except UpdateError:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(tmp, ignore_errors=True)
        hint = tls_transport_hint(e)
        raise UpdateError("download failed: %s%s" % (e, " — " + hint if hint else "")) from e

    if plat == osenv.MACOS:
        try:
            return _apply_macos(dest, tmp, relaunch, bundle_override)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)  # bundle is installed; tmp no longer needed
    if plat in (osenv.WINDOWS, osenv.WSL):
        try:
            # On success the detached helper consumes tmp after we exit, so DON'T
            # clean it here; only clean if we raise before spawning anything.
            return _apply_windows_dir(dest, tmp, relaunch, target_version=info.latest)
        except UpdateError:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    shutil.rmtree(tmp, ignore_errors=True)
    raise UpdateError("auto-update isn't supported on %s" % plat)


def _apply_macos(zip_path: str, tmp: str, relaunch: bool, bundle_override: str | None) -> str:
    bundle = bundle_override or macos_bundle_path()
    if not bundle:
        raise UpdateError("couldn't locate the .app bundle to replace")
    # Honor apply_update's "raises UpdateError on any problem" contract: ditto and
    # rename can raise CalledProcessError/OSError, which the CLI would otherwise
    # surface as a raw traceback (the GUI worker's broad except hid it).
    try:
        subprocess.run(["ditto", "-x", "-k", zip_path, tmp], check=True)
    except (OSError, subprocess.SubprocessError) as e:
        raise UpdateError("failed to extract the update: %s" % e) from e
    new_app = os.path.join(tmp, "claude-continue.app")
    if not os.path.isdir(new_app):
        raise UpdateError("update archive didn't contain claude-continue.app")
    backup = bundle + ".old"
    shutil.rmtree(backup, ignore_errors=True)
    try:
        os.rename(bundle, backup)  # macOS lets us move an in-use bundle aside
    except OSError as e:
        raise UpdateError("couldn't move the current app aside: %s" % e) from e
    try:
        subprocess.run(["ditto", new_app, bundle], check=True)
    except Exception as e:  # noqa: BLE001 - roll back to the old bundle
        shutil.rmtree(bundle, ignore_errors=True)
        try:
            os.rename(backup, bundle)
        except OSError as rollback_err:
            # The restore itself failed — don't bury it under a raw OSError that hides
            # the original cause and leaves nothing at the app path. Name the backup so
            # the user can recover by hand.
            raise UpdateError(
                "install failed (%s) AND rollback failed (%s); your previous app is at "
                "%s — rename it back to %s manually" % (e, rollback_err, backup, bundle)
            ) from e
        raise UpdateError("install failed, rolled back: %s" % e) from e
    shutil.rmtree(backup, ignore_errors=True)
    if relaunch:
        _spawn_macos_relauncher(bundle)
    return bundle


def _spawn_macos_relauncher(bundle: str) -> None:
    """Detached helper: wait for THIS process to exit, then open the new bundle.
    Avoids LaunchServices re-activating the old dying instance."""
    # Capped wait (~30s): kill -0 only proves *a* process holds the PID, not that it's
    # still us — a recycled or never-dying PID would otherwise hang the helper forever.
    # After the cap we relaunch anyway (the app exits in ~1s in practice).
    script = (
        "#!/bin/sh\n"
        "i=0\n"
        "while kill -0 %d 2>/dev/null && [ $i -lt 100 ]; do sleep 0.3; i=$((i+1)); done\n" % os.getpid()
        + "open %s\n" % shlex.quote(bundle)
        + _SH_DELETE_SELF_AND_FOLDER
    )
    path = private_script_path("claude-continue-relaunch.sh")
    with open(path, "x") as f:
        f.write(script)
    os.chmod(path, 0o755)
    subprocess.Popen(["/bin/sh", path], **osenv.detached_popen_kwargs())


_HELPER_PREFIX = "cc-helper-"
# Everything this app ever writes into one of those folders. A folder holding
# anything else isn't ours, whatever its name, and is left alone.
_HELPER_FILES = frozenset({
    "claude-continue-update.cmd", "claude-continue-remove.cmd",
    "claude-continue-remove.sh", "claude-continue-relaunch.sh",
    "cc-update-wait.txt", "cc-remove-wait.txt",
})


def private_script_path(name: str) -> str:
    """A path for a helper script inside a fresh folder of its own.

    A fixed name in the temp folder let two instances overwrite each other's
    script while cmd.exe was still reading it (cmd reads a batch file by offset),
    let the first script's ``del "%~f0"`` delete the second, and on a shared /tmp
    let another account plant a file or a symlink at that name before we wrote
    it. mkdtemp makes the folder with owner-only access and a unique name; the
    caller opens the file with mode "x" so it is always new. The script removes
    the folder when it ends (``_DELETE_SELF_AND_FOLDER``, ``_SH_DELETE_SELF_AND_FOLDER``);
    on Windows a later launch of the app reaps one left behind (see
    remove_helper_folder)."""
    return os.path.join(tempfile.mkdtemp(prefix=_HELPER_PREFIX), name)


# How a sh helper ends: itself, then its private folder (empty by then; rmdir
# removes nothing else). The .cmd helpers end with _DELETE_SELF_AND_FOLDER.
_SH_DELETE_SELF_AND_FOLDER = 'rm -f "$0"; rmdir "$(dirname "$0")" 2>/dev/null\n'


# Characters that would break the swap .cmd if they appeared in a substituted
# path. ``"`` ends the quoted token; ``%`` triggers cmd variable expansion even
# inside quotes; ``& < > | ^`` are cmd operators/escape; CR/LF end a statement.
# ``% & ^`` are legal in Windows names (an account called A&B has such a profile
# folder); ``< > | "`` and CR/LF are not. Every path in the scripts is quoted and
# the helper's command line keeps its path one quoted word (cmd_script_command).
# Of the legal ones, ``%`` breaks a path written into a script (Update's names the
# download folder under temp: a lone % is dropped there); on a command line only
# a ``%NAME%`` of a defined variable would. ``& ^`` break neither: they, and ``%``
# where it wouldn't break anything, are refused as a precaution.
_BAT_UNSAFE_CHARS = set('%&<>|^"') | {"\r", "\n"}


def preflight() -> None:
    """Raise UpdateError now for what would stop an update after its download: on
    Windows, a temp folder the helper can't run from. The front ends call it before
    they say "downloading", and apply_update calls it again."""
    if osenv.detect() == "windows":
        _assert_swap_safe_path(tempfile.gettempdir(), "the temp folder")


def cmd_script_command(path: str) -> str:
    """The command line that runs the .cmd helper at ``path``. A list such as
    ``["cmd", "/c", path]`` quotes the path only when it has a space, and cmd then
    drops those quotes when the path also holds ``( ) @`` or ``&`` (a profile folder
    like ``John (Work)``): it ran other commands, never the helper. ``/s`` strips
    only the outer pair of ``""path""``, so the path stays one quoted word; ``/d``
    skips the AutoRun commands a user may have set for every cmd; ``/v:off`` keeps a
    ``!`` in the path when delayed expansion is on for every cmd in the registry.
    (``% & ^`` are refused before this, see _BAT_UNSAFE_CHARS.)"""
    return 'cmd /d /v:off /s /c ""%s""' % path


def _assert_swap_safe_path(path: str, label: str) -> None:
    bad = sorted(_BAT_UNSAFE_CHARS & set(path))
    if bad:
        raise UpdateError(
            "%s contains characters that would break the helper script (%s): %r"
            % (label, " ".join(repr(c) for c in bad), path)
        )


_WIN_EXE_NAME = "claude-continue.exe"


def foreign_entries(install_dir: str) -> list:
    """Names in ``install_dir`` that are not part of the app, sorted.

    Update moves this whole folder aside and drops the backup; Remove deletes it with
    ``rmdir /S /Q``. Both used to trust that the exe's folder holds nothing else. An
    exe and ``_internal`` unpacked straight into Downloads, the Desktop or a tools
    folder took every other file there with them. Raises OSError when the folder
    can't be listed (treat that as "not ours to touch")."""
    ours = {_WIN_EXE_NAME.lower(), "_internal", (_WIN_EXE_NAME + _PENDING_SUFFIX).lower()}
    return sorted(name for name in os.listdir(install_dir) if name.lower() not in ours)


def assert_app_only_folder(install_dir: str) -> None:
    """Raise UpdateError unless ``install_dir`` holds the app and nothing else."""
    try:
        extra = foreign_entries(install_dir)
    except OSError as e:
        raise UpdateError("couldn't check the app folder %s: %s" % (install_dir, e)) from e
    if extra:
        shown = ", ".join(extra[:5]) + (" …" if len(extra) > 5 else "")
        raise UpdateError(
            "the app folder %s also holds other files (%s); to keep them safe, this "
            "won't move or delete that folder — put claude-continue in a folder of its "
            "own and try again" % (install_dir, shown))


def _install_dir() -> str:
    """The directory the one-dir Windows build lives in (the exe's parent).

    The Windows release is a PyInstaller *one-dir* build: ``claude-continue.exe``
    sits next to an ``_internal\\`` folder holding ``python311.dll`` and the rest.
    The unit of install/update/removal is therefore this whole directory, not the
    single exe — the one-file build's per-launch %TEMP% unpack of python311.dll is
    what antivirus heuristics (e.g. IPVanish Threat Protection) blocked."""
    return os.path.dirname(os.path.realpath(sys.executable))


def _safe_extract(zf: zipfile.ZipFile, dest: str) -> None:
    """Extract ``zf`` into ``dest``, refusing any entry that would escape ``dest``
    (zip-slip). The asset is SHA-256-verified already, but a traversal guard is
    cheap insurance against a crafted archive."""
    dest_abs = os.path.realpath(dest)
    for member in zf.namelist():
        target = os.path.realpath(os.path.join(dest, member))
        if target != dest_abs and not target.startswith(dest_abs + os.sep):
            raise UpdateError("refusing zip entry that escapes the target: %r" % member)
    zf.extractall(dest)


def windows_dir_swap_script(install_dir: str, new_tree: str, relaunch: bool, *,
                            pid: int, wait_s: int = 30) -> str:
    """The .cmd that waits for us to exit, swaps the whole install DIRECTORY, then
    relaunches and cleans up. All paths here are app-controlled (never the asset
    name). The new build is a *directory* (one-dir), so this swaps a folder — the
    Windows analogue of the macOS bundle swap, with the v0.8.x PID-wait.

    Console-less (CREATE_NO_WINDOW). It first ``cd``s to ``%TEMP%`` so it never
    holds the install dir as its own CWD — Windows refuses to rename/delete a
    directory that is any live process's current directory, and a double-clicked
    one-dir app passes its install-dir CWD down to this helper (Popen also sets
    cwd; the ``cd`` is belt-and-suspenders). Then the wait POLLS for our ``pid`` to
    disappear via FILE REDIRECTION (anonymous pipes don't connect window-less) with
    ``waitfor`` for each ~1s delay (``timeout``/``ping`` don't block window-less),
    hard-capped by a counter so it can never hang. A failed/absent ``tasklist``
    (checked via errorlevel) is treated as "can't confirm exit" and keeps waiting —
    never a swap-while-alive.

    Only once our process is gone (so the loaded DLLs are unlocked) does it swap.
    The PRIMARY path is an atomic directory rename:
      * clear any stale ``<dir>.old`` backup,
      * ``move`` the live install dir aside to ``<dir>.old`` (same-volume rename),
      * ``robocopy /MOVE`` the new tree into place (cross-volume safe; robocopy
        exit code >= 8 is a real failure),
      * ROLL BACK if robocopy failed or the new exe is missing: drop the partial
        tree, then restore ``<dir>.old`` — but ONLY if the partial was actually
        cleared. ``move`` into a still-present dir would NEST the backup inside it
        (stranding the only good copy), so when the drop fails we leave ``<dir>.old``
        at the top level (where ``cleanup_stale_update`` looks) and never nest,
      * the backup is dropped only on a clean success or a completed restore — never
        when it is the only surviving copy,
      * relaunch only if an exe actually exists at the install path.

    FALLBACK (``:ccinplace``) when the move-aside fails — i.e. another process holds
    the install dir open (an Explorer window on it, antivirus scanning, or another
    process whose current directory is it). Windows refuses to rename such a
    directory even though FILE writes inside it still succeed, so the rename path
    can't proceed; previously this just bailed un-updated. Now it overwrites the new
    tree IN PLACE (no rename), which only needs file-level access:
      * back up the held install to ``<dir>.old`` first (a COPY, which only READS the
        held dir, so it works while it's locked) — so a partial overwrite is never
        left stranded,
      * if the backup itself fails, do nothing and relaunch the intact old app,
      * ``robocopy /E /IS /IT`` the new tree's files over the live install (no
        rename, no purge: orphaned files from the old version are harmless for a
        one-dir build). ``/IS /IT`` force robocopy to COPY rather than SYNC: by
        default it silently SKIPS a file whose size and mtime match the target
        ("Same" class), and the intent here is an unconditional overwrite —
        without it a same-size file landing on the same mtime tick stays at the
        old version while robocopy still exits success,
      * if that overwrite fails or leaves no exe, RESTORE the old files from the
        backup over the partial tree (never leave a version-mismatched half-tree —
        that's the "failed to load Python DLL" footgun); ``/IS /IT`` again, so a
        "Same"-classified partial file can't survive the restore,
      * drop the backup only once the install has a working exe again.

    Validated on real Windows: the rename path against a clean install, and the
    in-place path against a held-open install dir (see the integration tests)."""
    old = install_dir + ".old"
    done = old + _OLD_DONE_SUFFIX
    lock = install_dir + _SWAP_LOCK_SUFFIX
    exe = install_dir + "\\" + _WIN_EXE_NAME
    # beside the script, in its own private folder (see private_script_path)
    wait_file = "%~dp0cc-update-wait.txt"
    lines = [
        "@echo off",
        # Ours only if THIS helper made the lock below. The app it relaunches inherits
        # this environment, and so would the next update's helper: start clean.
        'set "_cclock="',
        # NEVER hold the install dir as our CWD: Windows refuses to rename/delete a
        # directory that is any live process's current directory, and this helper
        # inherits the (double-clicked) app's CWD = the install dir. Move to %TEMP%
        # first (Popen also sets cwd, but this is cheap belt-and-suspenders).
        'cd /d "%TEMP%"',
        # Wait for our PID to exit (file-redirection poll; %%_i%% caps the loop).
        "set _i=0",
        ":ccwait",
        'tasklist /FI "PID eq %d" /NH > "%s" 2>NUL' % (pid, wait_file),
        # tasklist failed/absent -> can't confirm exit; keep waiting, never swap.
        "if errorlevel 1 goto cctick",
        'findstr /C:"%d" "%s" >NUL || goto ccswap' % (pid, wait_file),
        ":cctick",
        "set /a _i+=1",
        # cap hit but our PID is STILL alive -> give up: do NOT swap (the running app
        # locks its dir, so move-aside fails) or relaunch (which would spawn a 2nd
        # instance). The pending stamp stays, so cleanup_stale_update warns next launch.
        "if %%_i%% GEQ %d goto ccgiveup" % wait_s,
        "waitfor /t 1 ClaudeContinuePoll >NUL 2>&1",
        "goto ccwait",
        ":ccswap",
        'del "%s" >NUL 2>&1' % wait_file,
        # One swap of this install at a time: a second helper (two app windows both
        # updating) would clear the backup the first had just made. mkdir is atomic;
        # the folder is removed at :ccend by the helper that made it. The owner note
        # inside lets a later Update click (assert_no_unresolved_backup) tell one a
        # killed helper left from a stranger's folder. When it can't be made and isn't
        # there (the folder beside the install refuses writes), no update is under way:
        # start the app again, untouched, rather than leave it closed. When it is
        # there, another helper may be swapping: starting the app could hold its files.
        'mkdir "%s" >NUL 2>&1 || if exist "%s\\" (goto ccend) else (goto ccrelaunch)'
        % (lock, lock),
        "set _cclock=1",
        # A folder next to the install that refuses a small file (disk full, an
        # antivirus hold, a locked-down ACL) would fail the swap partway, so don't
        # start one. The app has exited by now: start it again, untouched.
        '(echo %s> "%s\\owner") || goto ccrelaunch' % (_SWAP_LOCK_OWNER, lock),
        # A backup an earlier update kept (no completion marker) may be the only
        # intact copy: never clear it to make room (assert_no_unresolved_backup
        # refuses before this script is written; this covers a race with it).
        'if exist "%s" if not exist "%s" goto ccrelaunch' % (old, done),
        # Clear a marked earlier backup. One that won't go (a file in it held open)
        # stops the swap: `move` onto a folder that exists puts the install INSIDE
        # it, where a later cleanup of the backup would delete it. Its marker stays
        # with it, so the next launch finishes the removal instead of offering the
        # remnant as "the previous version".
        'rmdir /S /Q "%s" >NUL 2>&1' % old,
        'if exist "%s" goto ccrelaunch' % old,
        # A marker left by an earlier update would vouch for THIS swap's backup: the
        # next launch would drop <dir>.old even if this swap fails. Clear it before the
        # move, and don't swap at all if it won't go.
        'del "%s" >NUL 2>&1' % done,
        'if exist "%s" goto ccrelaunch' % done,
        'del "%s" >NUL 2>&1' % (old + _OLD_TOLD_SUFFIX),
        'move /Y "%s" "%s" >NUL 2>&1' % (install_dir, old),
        # move-aside didn't free the path (the dir is held open) -> in-place fallback
        # instead of bailing un-updated.
        'if exist "%s" goto ccinplace' % exe,
        # copy the new tree in (robocopy is cross-volume safe; /MOVE clears source).
        'robocopy "%s" "%s" /E /MOVE /NFL /NDL /NJH /NJS /NP /R:1 /W:1 >NUL' % (new_tree, install_dir),
        "if errorlevel 8 goto ccrollback",
        'if exist "%s" goto ccok' % exe,   # success: the new tree landed
        ":ccrollback",
        # new tree didn't land -> drop any partial tree, then restore the old install.
        'rmdir /S /Q "%s" >NUL 2>&1' % install_dir,
        # if the partial couldn't be cleared, do NOT move: `move` would NEST the
        # backup INSIDE the leftover dir (Windows move-into-existing-dir semantics),
        # stranding the only good copy. Leave <dir>.old at the top level instead, so
        # cleanup_stale_update still sees it.
        'if exist "%s" goto ccrelaunch' % install_dir,
        'move /Y "%s" "%s" >NUL 2>&1' % (old, install_dir),
        # Never on to :ccok from here: if that move failed, <dir>.old is the only
        # copy left and :ccok would delete it. A move that worked left nothing to drop.
        "goto ccrelaunch",
        ":ccok",
        # drop the backup — reached only on a clean success or a completed restore,
        # NEVER when <dir>.old is the only surviving copy. The marker says so to the
        # next launch, which finishes a removal that a still-locked file blocked here;
        # without it, cleanup_stale_update keeps <dir>.old (see there).
        'echo ok> "%s"' % done,
        'rmdir /S /Q "%s" >NUL 2>&1' % old,
        'if not exist "%s" del "%s" >NUL 2>&1' % (old, done),
        ":ccrelaunch",
    ]
    if relaunch:
        # only relaunch if an exe actually exists at the path (new or rolled-back).
        lines.append('if exist "%s" start "" "%s"' % (exe, exe))
    lines += [
        "goto ccend",
        # --- in-place fallback (the install dir is held open, so it can't be renamed
        # aside). Overwrite files in place; a held dir blocks RENAME, not file writes.
        ":ccinplace",
        # back up the held install (a copy READS the locked dir, which is allowed) so
        # a partial overwrite can be undone.
        'robocopy "%s" "%s" /E /NFL /NDL /NJH /NJS /NP /R:1 /W:1 >NUL' % (install_dir, old),
        # couldn't even back up -> don't risk an overwrite; relaunch the intact old app.
        "if errorlevel 8 goto ccrelaunch",
        # overwrite the new tree's files over the live install (no rename, no purge).
        # /IS /IT: COPY, don't sync — robocopy otherwise SKIPS "Same" files (equal
        # size + mtime) and would leave them at the old version while exiting success.
        'robocopy "%s" "%s" /E /IS /IT /NFL /NDL /NJH /NJS /NP /R:2 /W:3 >NUL' % (new_tree, install_dir),
        "if errorlevel 8 goto ccinrestore",
        'if exist "%s" goto ccindone' % exe,   # success: new exe is in place
        ":ccinrestore",
        # overwrite failed partway -> restore the old files over the partial tree so we
        # never leave a version-mismatched half-install (the DLL-load footgun).
        # /IS /IT for the same reason as the overwrite: an unconditional copy-back.
        'robocopy "%s" "%s" /E /IS /IT /NFL /NDL /NJH /NJS /NP /R:2 /W:3 >NUL' % (old, install_dir),
        # the restore ITSELF can fail partway: robocopy writes the root exe BEFORE it
        # recurses into _internal, so an exe at the path does NOT prove a complete
        # restore. If the restore didn't finish, the tree is still mismatched -> keep
        # <dir>.old (the only intact copy, where cleanup_stale_update looks) and do NOT
        # drop it or relaunch. Without this, exe-present alone would fall to :ccindone,
        # delete the backup, and relaunch a bricked install with no recovery copy.
        "if errorlevel 8 goto ccend",
        # restore left no exe at all -> same: keep the backup, don't relaunch.
        'if not exist "%s" goto ccend' % exe,
        ":ccindone",
        # drop the backup — reached only when the install has a complete, working tree
        # (new on overwrite success, fully-restored old after a completed restore).
        'echo ok> "%s"' % done,
        'rmdir /S /Q "%s" >NUL 2>&1' % old,
        'if not exist "%s" del "%s" >NUL 2>&1' % (old, done),
        "goto ccrelaunch",
        ":ccgiveup",
        # reached only when the wait cap expired with our PID still alive: tidy the wait
        # file and exit WITHOUT swapping or relaunching (the install is untouched).
        'del "%s" >NUL 2>&1' % wait_file,
        ":ccend",
        'if defined _cclock del "%s\\owner" >NUL 2>&1' % lock,
        'if defined _cclock rmdir "%s" >NUL 2>&1' % lock,
        _DELETE_SELF_AND_FOLDER,
    ]
    return "\r\n".join(lines) + "\r\n"


def _allow_foreground_handoff() -> None:
    """Best-effort: let the next process (the relaunched app) take the foreground
    after we exit, so its window isn't stuck behind whatever the user clicked."""
    try:
        import ctypes
        ctypes.windll.user32.AllowSetForegroundWindow(-1)  # type: ignore[attr-defined]  # ASFW_ANY; windll is Windows-only
    except (OSError, AttributeError):
        pass


_PENDING_SUFFIX = ".cc-update-pending"
# The last line of a helper script: delete the script, then its private folder (empty
# by then; a plain rmdir leaves it otherwise). One line, as cmd stops reading a file
# that is gone.
_DELETE_SELF_AND_FOLDER = 'del "%~f0" & rmdir "%~dp0" >NUL 2>&1'
# Written by the swap script beside <install>.old once the install is complete again, so
# a later launch knows the backup is no longer the only intact copy.
_OLD_DONE_SUFFIX = ".done"
_OLD_TOLD_SUFFIX = ".told"  # the "kept the backup" warning was shown
# <install>.swap: a folder a swap helper holds while it works (see the script).
_SWAP_LOCK_SUFFIX = ".swap"
_SWAP_LOCK_STALE_S = 3600
# How far ahead of now a lock's date may be and still be a fresh one (coarse file
# times, a share's clock); further ahead, it is a leftover dated wrong.
_LOCK_CLOCK_SKEW_S = 300
_SWAP_LOCK_OWNER = "claude-continue update"


def swap_lock_left_by_us(lock: str) -> bool:
    """Whether ``lock`` looks like a swap helper's: a real folder holding nothing, or
    only our owner note. Read-only; False when it can't be read."""
    try:
        if _is_link(lock) or not os.path.isdir(lock):
            return False
        held = os.listdir(lock)
        if held == []:
            return True
        owner = os.path.join(lock, "owner")
        if held != ["owner"] or _is_link(owner):
            return False
        limit = len(_SWAP_LOCK_OWNER) + 8  # ours is the marker and a line end
        with open(owner, "rb") as f:
            head = f.read(limit + 1)  # bounded: it may not be ours
        return (len(head) <= limit
                and head.decode("utf-8", "replace").strip() == _SWAP_LOCK_OWNER)
    except OSError:
        return False


def _refuse_for_swap_lock(lock: str) -> None:
    """Raise UpdateError saying what ``<install>.swap`` is: an update helper would
    find it taken and quietly do nothing. Never removed here: every way of removing
    it that was tried could race a helper taking it, and two swaps at once can clear
    the backup. Returns if it was gone by the time it was looked at."""
    try:
        stamp = os.path.getmtime(lock)
    except OSError:
        stamp = time.time()
    ours = swap_lock_left_by_us(lock)
    if not os.path.lexists(lock):
        return  # its helper just finished
    if not ours:
        raise UpdateError("%s is in the way of the update, and it isn't one this app "
                          "left. Look at what it holds and move it elsewhere, then try "
                          "again" % lock)
    now = time.time()
    # A lock dated in the future (a clock that was ahead, copied timestamps) would
    # read as in progress until that date: treat it as one that didn't finish.
    if stamp <= now + _LOCK_CLOCK_SKEW_S and now - stamp < _SWAP_LOCK_STALE_S:
        try:
            when = "after %s" % time.strftime(
                "%H:%M", time.localtime(stamp + _SWAP_LOCK_STALE_S))
        except (OSError, OverflowError, ValueError):
            when = "an hour after it was made"
        raise UpdateError("another update of this app is in progress, or one stopped "
                          "recently (%s). Try again in a few minutes; %s it counts as "
                          "stopped" % (lock, when))
    raise UpdateError("an update that didn't finish left %s. Restart Windows so no "
                      "update helper can still be running, then delete that folder "
                      "and try again" % lock)


def assert_no_unresolved_backup(install: str) -> None:
    """Refuse to update while another update's lock is there (_refuse_for_swap_lock),
    or while a backup an earlier update kept is still there: the swap clears
    ``<install>.old`` to make room for the new backup, and one without a completion
    marker may be the only intact copy of the app."""
    lock = install + _SWAP_LOCK_SUFFIX
    if os.path.lexists(lock):
        _refuse_for_swap_lock(lock)
    old = install + ".old"
    if os.path.isdir(old) and not os.path.isfile(old + _OLD_DONE_SUFFIX):
        raise UpdateError(
            "an earlier update kept the previous version at %s. If this version "
            "works, delete that folder and try Update again; if it doesn't, copy "
            "that folder back over %s" % (old, install))


def _apply_windows_dir(zip_path: str, tmp: str, relaunch: bool, target_version: str | None = None) -> str:
    """Extract the one-dir zip and spawn the detached directory-swap helper.

    Returns the exe path on success (helper spawned). Raises UpdateError on any
    problem BEFORE spawning, leaving the running install untouched."""
    exe = os.path.realpath(sys.executable)
    install = os.path.dirname(exe)
    # Refuse to build a malformed .cmd (which could fail mid-swap) — fail the
    # update cleanly instead, leaving the running app intact.
    _assert_swap_safe_path(install, "the app folder")
    assert_app_only_folder(install)
    assert_no_unresolved_backup(install)
    # Extract in-process (stdlib zipfile, no shell-out) so we can validate the tree
    # before touching the install. The release zip wraps a top-level claude-continue/.
    extract_to = os.path.join(tmp, "extracted")
    try:
        os.makedirs(extract_to, exist_ok=True)
        with zipfile.ZipFile(zip_path) as zf:
            _safe_extract(zf, extract_to)
    except UpdateError:
        raise
    except (OSError, zipfile.BadZipFile) as e:
        raise UpdateError("failed to extract the update: %s" % e) from e
    new_tree = os.path.join(extract_to, "claude-continue")
    if not os.path.isfile(os.path.join(new_tree, _WIN_EXE_NAME)):
        raise UpdateError("update archive didn't contain claude-continue\\%s" % _WIN_EXE_NAME)
    _assert_swap_safe_path(new_tree, "the download path")
    try:
        script_path = private_script_path("claude-continue-update.cmd")
        # newline="" so the \r\n line endings aren't re-translated to \r\r\n.
        with open(script_path, "x", newline="") as f:
            f.write(windows_dir_swap_script(install, new_tree, relaunch, pid=os.getpid()))
        # CREATE_NO_WINDOW (not DETACHED): a detached cmd's pipes/ping fail, and the
        # script is written to tolerate the no-console environment (see above).
        # cwd=%TEMP%: the helper must NOT inherit our install-dir CWD, or Windows
        # would block the move/rmdir of that very directory (it's a live CWD).
        subprocess.Popen(cmd_script_command(script_path), cwd=tempfile.gettempdir(),
                         **osenv.no_window_kwargs())
    except (OSError, subprocess.SubprocessError) as e:
        raise UpdateError("couldn't launch the Windows update helper: %s" % e) from e
    # Pending stamp — written only AFTER the helper actually spawned, so a failed spawn
    # leaves no stamp (hence no false "the last update didn't complete" warning on the
    # next launch). Inside the install dir next to the exe: a clean swap moves the dir
    # aside leaving the new tree stamp-less (no warning); a rollback restores it so
    # cleanup_stale_update warns. The return only means "helper spawned", not "swapped".
    try:
        with open(exe + _PENDING_SUFFIX, "w") as f:
            f.write((target_version or "").strip())
    except OSError:
        pass  # best-effort
    if relaunch:
        _allow_foreground_handoff()
    return exe


def _reap_backup_under_swap_lock(install: str, old: str, done: str) -> None:
    """Delete a marked backup while holding the swap helper's own lock: unlocked, a
    helper starting meanwhile could clear the marker and make a NEW backup at the
    same path, the swap's only intact copy, and this would delete that. Skipped
    while another holds the lock (a swap under way); the next launch tries again."""
    lock = install + _SWAP_LOCK_SUFFIX
    try:
        os.mkdir(lock)
    except OSError:
        return
    try:
        with open(os.path.join(lock, "owner"), "w") as f:
            f.write(_SWAP_LOCK_OWNER + "\n")
        if os.path.isfile(done):  # re-read under the lock
            shutil.rmtree(old, ignore_errors=True)
    finally:
        # each on its own: a note that was never written must not keep the lock
        for undo in (lambda: os.remove(os.path.join(lock, "owner")),
                     lambda: os.rmdir(lock)):
            try:
                undo()
            except OSError:
                pass  # left with our owner note: Update says what it is


def cleanup_stale_update() -> str | None:
    """Tidy up after a previous Windows self-update; return a one-line warning if
    the last update silently failed, else None. Best-effort; never raises.

    Three jobs: (1) remove the ``<install>.old`` DIRECTORY the swap left behind
    (locked until old processes exit, so we finish it here on the next launch);
    (2) reap leaked ``cc-update-*`` temp dirs from apply_update; (3) check the
    pending stamp — if it survived and we're still on the old version, the swap
    didn't land."""
    if not (is_frozen() and osenv.detect() in (osenv.WINDOWS, osenv.WSL)):
        return None
    warning = None
    exe = os.path.realpath(sys.executable)
    install = os.path.dirname(exe)
    old = install + ".old"
    done = old + _OLD_DONE_SUFFIX
    told = old + _OLD_TOLD_SUFFIX
    try:
        # Reap the leftover only when the swap script marked it as safe to drop: it
        # writes the marker on the two paths that end with a complete install. An exe
        # at the path proves nothing on its own — a robocopy that failed partway
        # leaves the new exe without its _internal folder (and then relaunches it),
        # and a restore that stopped partway writes the old exe first — and in both
        # cases <install>.old is the only intact copy.
        if os.path.isdir(old):
            if os.path.isfile(exe) and os.path.isfile(done):
                _reap_backup_under_swap_lock(install, old, done)
            elif not os.path.exists(told):
                # Once: a backup left by an older build's swap (which wrote no marker)
                # is kept for good, and saying so at every launch helps no one. No
                # update runs while it is kept (assert_no_unresolved_backup); this
                # note goes once the user deletes or restores the folder.
                warning = ("an update didn't finish cleanly; the previous version is kept "
                           "at %s — if this version misbehaves, copy that folder back; "
                           "otherwise you can delete it" % old)
                with open(told, "w") as f:
                    f.write("shown\n")
        for note in (done, told):
            if os.path.isfile(note) and not os.path.isdir(old):
                os.remove(note)
        # A lock a killed helper left is never removed by the app: Update says
        # whose it is and what to do (assert_no_unresolved_backup).
    except OSError:
        pass  # still locked, or vanished — next launch tries again
    # pending stamp: a surviving stamp whose target version is newer than the one
    # we're now running means the swap silently failed (Windows returns before it).
    try:
        pending = exe + _PENDING_SUFFIX
        if os.path.exists(pending):
            with open(pending) as f:
                want = f.read().strip()
            os.remove(pending)  # clear it so we warn at most once
            if want and is_newer(want, __version__):
                failed = "the last update to %s didn't complete" % want
                # Together with the kept-backup note, which is shown only once: one
                # replacing the other lost the way back.
                warning = ((failed + "; " + warning) if warning else failed
                           + " — try Update again. If it keeps failing, check that %s "
                           "can be written to" % os.path.dirname(install))
    except OSError:
        pass
    # reap leaked temp dirs from apply_update's mkdtemp(prefix="cc-update-"), but ONLY
    # ones older than an hour: a concurrently-running update's helper still needs its
    # fresh cc-update-* dir as the swap source, so reaping unconditionally could race a
    # second instance's in-flight update (an update lands in seconds/minutes — anything
    # older is a crashed/interrupted leftover).
    try:
        import glob
        cutoff = time.time() - 3600
        for d in glob.glob(os.path.join(tempfile.gettempdir(), "cc-update-*")):
            try:
                if os.path.isdir(d) and os.path.getmtime(d) < cutoff:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                continue  # vanished / locked — next launch tries again
        for d in glob.glob(os.path.join(tempfile.gettempdir(), _HELPER_PREFIX + "*")):
            try:
                if os.path.isdir(d) and os.path.getmtime(d) < cutoff:
                    remove_helper_folder(d)
            except OSError:
                continue
    except OSError:
        pass
    return warning


def _is_link(path: str) -> bool:
    """A symlink, or on Windows any reparse point (a junction is one)."""
    st = os.lstat(path)
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def remove_helper_folder(path: str) -> bool:
    """Remove a helper-script folder of ours: only the files this app writes there,
    then the folder itself, which fails if anything else is in it. Returns whether
    it is gone. Never recursive: a folder that merely shares the name keeps its
    contents. Nothing is followed: a link or junction, as the folder or inside it,
    leads somewhere this app didn't make."""
    try:
        if _is_link(path) or not os.path.isdir(path):
            return False
        names = os.listdir(path)
        if any(name not in _HELPER_FILES or _is_link(os.path.join(path, name))
               or not stat.S_ISREG(os.lstat(os.path.join(path, name)).st_mode)
               for name in names):
            return False
    except OSError:
        return False
    try:
        for name in names:
            os.remove(os.path.join(path, name))
        os.rmdir(path)
    except OSError:
        return False
    return True
