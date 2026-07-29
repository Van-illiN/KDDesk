"""Client-side auto-update: checking, downloading, and installing new
versions (project plan, stage 8Д.1).

Pure logic (manifest checking, download+verify, install-result parsing)
lives in module-level functions, separate from the asyncio/Qt wiring in
:class:`Updater` at the bottom - the same split ``app/trust.py``/
``app/identity.py`` use, and for the same reason: these functions are unit
tested without a network connection or a ``QApplication``.

See ``shared/update_manifest.py`` for the manifest format/signature scheme
and ``PROJECT_PLAN.md``'s "8Д" section for the behaviour this implements.
Release-side tooling (signing, publishing) lives in ``client/release_tools.py``
and never ships inside the ``.exe`` (see ``kddesk.spec``) - this module is
the other, verifying side of that split.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ValidationError
from update_manifest import (
    DOWNLOAD_BASE_URL,
    MANIFEST_FORMAT_VERSION,
    UpdateManifest,
    compare_versions,
    verify_manifest,
)

from app.paths import kddesk_data_dir, update_download_dir, update_pending_marker_path

logger = logging.getLogger(__name__)

MANIFEST_URL = DOWNLOAD_BASE_URL.rstrip("/") + "/version.json"

_MAX_INSTALLER_SIZE = 300 * 1024 * 1024  # generous ceiling over any real installer
_FETCH_TIMEOUT_SECONDS = 15.0
_DOWNLOAD_TIMEOUT_SECONDS = 60.0
_CHUNK_SIZE = 65536
_ERROR_CANCELLED = 1223  # Windows ERROR_CANCELLED - user declined the UAC prompt
_WAIT_ITERATIONS = 120  # ~2 minutes at ~1s/iteration - see spawn_update_watcher

# A 121 MB download at 64 KB/chunk is ~1900 chunks - calling on_progress on
# every one of them would flood Qt's event queue (project plan, stage 8Е: a
# live acceptance run's banner sat on an unchanged "загрузка" for the whole
# ~3 minutes since there was no progress reporting at all yet). Throttled on
# both axes so neither a fast LAN nor a slow link over-reports.
_PROGRESS_MIN_INTERVAL_SECONDS = 0.2
_PROGRESS_MIN_PERCENT_STEP = 1


# --------------------------------------------------------------------------
# Persistent state (update_state.json) - only notified_tray_version, see
# this module's docstring and PROJECT_PLAN.md: "Позже" is deliberately
# in-memory only (Updater.deferred_version), never written here.
# --------------------------------------------------------------------------

_STATE_FORMAT_VERSION = 1


class UpdateState(BaseModel):
    format_version: int = _STATE_FORMAT_VERSION
    notified_tray_version: str | None = None


def _state_path(directory: Path) -> Path:
    return directory / "update_state.json"


def _quarantine(path: Path) -> None:
    if not path.exists():
        return
    path.replace(path.with_name(path.name + ".bak"))


def load_update_state(directory: Path | None = None) -> UpdateState:
    directory = directory if directory is not None else kddesk_data_dir()
    path = _state_path(directory)
    if not path.exists():
        return UpdateState()
    try:
        data = UpdateState.model_validate_json(path.read_text(encoding="utf-8"))
        if data.format_version != _STATE_FORMAT_VERSION:
            raise ValueError(f"unsupported format_version {data.format_version}")
    except (OSError, ValueError, ValidationError) as exc:
        logger.warning("Stored update state is unreadable/invalid (%s) - starting fresh.", exc)
        _quarantine(path)
        return UpdateState()
    return data


def mark_tray_notified(directory: Path | None, version: str) -> None:
    """Records that the tray notification for ``version`` has already been
    shown once (project plan, stage 8Д.1: one notification per version, not
    per check cycle)."""
    directory = directory if directory is not None else kddesk_data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    updated = load_update_state(directory).model_copy(update={"notified_tray_version": version})
    _state_path(directory).write_text(updated.model_dump_json(), encoding="utf-8")


# --------------------------------------------------------------------------
# Cross-restart "update pending" marker (project plan, stage 8Д.3)
#
# A live acceptance run left a machine unreachable for over an hour with
# no sign anything had failed - the watcher died silently and nothing else
# noticed. This marker is written right before the app quits to let the
# watcher install, and is only ever expected to survive to the next start
# if that install never finished.
# --------------------------------------------------------------------------


class _PendingUpdate(BaseModel):
    target_version: str


def write_update_pending_marker(target_version: str) -> None:
    path = update_pending_marker_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _PendingUpdate(target_version=target_version).model_dump_json()
    path.write_text(payload, encoding="utf-8")


def clear_update_pending_marker() -> None:
    update_pending_marker_path().unlink(missing_ok=True)


def check_update_pending_marker(current_version: str) -> str | None:
    """Returns the stale target version if a previous update never
    completed (marker present and its recorded version != current
    version). The marker is removed either way - a successful match
    (update completed) and a stale report both consume it, so it never
    accumulates across restarts."""
    path = update_pending_marker_path()
    if not path.exists():
        return None
    try:
        pending = _PendingUpdate.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError) as exc:
        logger.warning("Stored update-pending marker is unreadable (%s) - discarding.", exc)
        path.unlink(missing_ok=True)
        return None
    path.unlink(missing_ok=True)
    if pending.target_version == current_version:
        return None
    return pending.target_version


# --------------------------------------------------------------------------
# Manifest checking
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class NoUpdate:
    """Nothing to show - includes every silent-failure case (network error,
    bad signature, wrong origin, already up to date, deferred)."""


@dataclass(frozen=True)
class UpdateAvailable:
    manifest: UpdateManifest
    allow_later: bool  # False when own_version < manifest.min_supported_version


@dataclass(frozen=True)
class UnsupportedFormat:
    """This build doesn't understand the manifest's format_version at all -
    "update manually" banner, independent of trust (see check_for_update)."""


CheckOutcome = NoUpdate | UpdateAvailable | UnsupportedFormat

FetchManifest = Callable[[], bytes]


def load_trusted_keys(raw_keys: Sequence[str]) -> list[Ed25519PublicKey]:
    """Decodes ``app/update_keys.TRUSTED_RELEASE_PUBLIC_KEYS`` (base64 raw
    Ed25519 public keys) into verifier objects, once, at ``Updater``
    construction - not on every check."""
    return [
        Ed25519PublicKey.from_public_bytes(base64.b64decode(raw, validate=True)) for raw in raw_keys
    ]


def _url_matches_origin(url: str, base_url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    base = urllib.parse.urlsplit(base_url)
    return parsed.scheme == "https" and parsed.netloc == base.netloc


def check_for_update(
    fetch: FetchManifest,
    own_version: str,
    deferred_version: str | None,
    trusted_keys: Sequence[Ed25519PublicKey],
    download_base_url: str = DOWNLOAD_BASE_URL,
) -> CheckOutcome:
    """One check cycle - no I/O beyond ``fetch()``, no state mutation.
    ``deferred_version`` ("Позже") is passed in by the caller (kept in
    memory only, see this module's docstring) rather than read from disk
    here; ``notified_tray_version`` is entirely the GUI layer's concern
    around this function, not this function's.
    """
    try:
        raw = fetch()
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        logger.warning("Could not fetch/parse the update manifest (%s) - trying again later.", exc)
        return NoUpdate()

    if data.get("format_version") != MANIFEST_FORMAT_VERSION:
        # Deliberately no signature check here - a manifest in a format this
        # build doesn't know can't even be canonicalized against the current
        # model, so there's nothing to verify a signature over. This branch
        # only ever says "your client is too old to understand the server",
        # never anything that leads to installing code.
        logger.info(
            "Update manifest format_version %s is newer than this build understands.",
            data.get("format_version"),
        )
        return UnsupportedFormat()

    try:
        manifest = UpdateManifest.model_validate(data)
    except ValidationError as exc:
        logger.warning("Update manifest failed validation (%s) - ignoring this check.", exc)
        return NoUpdate()

    if not verify_manifest(manifest, trusted_keys):
        logger.error(
            "SECURITY EVENT: update manifest signature did not verify against any trusted "
            "key - manifest ignored entirely."
        )
        return NoUpdate()

    if not _url_matches_origin(manifest.url, download_base_url):
        logger.error(
            "SECURITY EVENT: update manifest url %r is not same-origin https with %r - "
            "manifest ignored entirely.",
            manifest.url,
            download_base_url,
        )
        return NoUpdate()

    if compare_versions(manifest.version, own_version) <= 0:
        logger.info("Up to date (own=%s, manifest=%s).", own_version, manifest.version)
        return NoUpdate()

    below_min = compare_versions(own_version, manifest.min_supported_version) < 0
    if (
        not below_min
        and deferred_version is not None
        and compare_versions(manifest.version, deferred_version) <= 0
    ):
        return NoUpdate()

    logger.info(
        "Update available: %s -> %s (allow_later=%s).", own_version, manifest.version, not below_min
    )
    return UpdateAvailable(manifest=manifest, allow_later=not below_min)


# --------------------------------------------------------------------------
# Download + verify
# --------------------------------------------------------------------------


class UpdateDownloadError(Exception):
    """Raised by :func:`download_installer` on a size-cap violation or a
    SHA256 mismatch - the caller's cue to show an error banner. Both cases
    already deleted whatever was written to disk before this is raised."""


FetchStream = Callable[[str], Iterator[bytes]]

# received bytes, total bytes expected (manifest.size) - called from
# whichever thread download_installer runs on (see Updater.download's
# docstring for how the GUI marshals this across the thread boundary).
ProgressCallback = Callable[[int, int], None]


def download_installer(
    fetch_stream: FetchStream,
    manifest: UpdateManifest,
    dest_dir: Path,
    on_progress: ProgressCallback | None = None,
) -> Path:
    """Downloads the installer named by ``manifest`` into ``dest_dir``,
    verifying its size and SHA256. ``fetch_stream`` is injected (a chunked
    bytes iterator over a URL) so tests never touch the network.

    ``on_progress``, if given, is called with (received, total) as bytes
    arrive - rate-limited to roughly once per 200ms and once per percentage
    point (see the module-level constants) so a megabyte-chunked download
    can't flood the caller with thousands of calls. The very last call (once
    the whole file has been read) always fires regardless of the limiter,
    so a caller driving a progress bar never gets stuck below 100%.
    """
    if manifest.size <= 0 or manifest.size > _MAX_INSTALLER_SIZE:
        raise UpdateDownloadError(f"объявленный размер установщика недопустим: {manifest.size}")

    dest_dir.mkdir(parents=True, exist_ok=True)
    installer_name = manifest.url.rsplit("/", 1)[-1]
    dest_path = dest_dir / installer_name

    logger.info("Downloading installer from %s (%d bytes expected).", manifest.url, manifest.size)
    digest = hashlib.sha256()
    last_progress_time = 0.0
    last_progress_percent = -1
    try:
        with dest_path.open("wb") as handle:
            written = 0
            for chunk in fetch_stream(manifest.url):
                written += len(chunk)
                # Never trust a declared Content-Length alone - a lying or
                # absent header must not let a runaway stream fill the disk.
                if written > manifest.size or written > _MAX_INSTALLER_SIZE:
                    raise UpdateDownloadError("скачанный файл превысил заявленный размер")
                handle.write(chunk)
                digest.update(chunk)
                if on_progress is not None:
                    now = time.monotonic()
                    percent = (written * 100) // manifest.size
                    if (
                        now - last_progress_time >= _PROGRESS_MIN_INTERVAL_SECONDS
                        and percent - last_progress_percent >= _PROGRESS_MIN_PERCENT_STEP
                    ):
                        on_progress(written, manifest.size)
                        last_progress_time = now
                        last_progress_percent = percent
    except Exception:
        dest_path.unlink(missing_ok=True)
        raise

    if on_progress is not None:
        on_progress(written, manifest.size)

    logger.info("Download finished: %s (%d bytes).", dest_path, written)

    if digest.hexdigest() != manifest.sha256:
        logger.error(
            "SECURITY EVENT: downloaded installer's SHA256 does not match the manifest - "
            "deleting it."
        )
        dest_path.unlink(missing_ok=True)
        raise UpdateDownloadError("контрольная сумма скачанного файла не совпала")

    logger.info("SHA256 verified OK for %s.", dest_path.name)
    return dest_path


def _fetch_manifest_bytes(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=_FETCH_TIMEOUT_SECONDS) as response:
        result: bytes = response.read()
        return result


def _fetch_installer_stream(url: str) -> Iterator[bytes]:
    with urllib.request.urlopen(url, timeout=_DOWNLOAD_TIMEOUT_SECONDS) as response:
        while True:
            chunk: bytes = response.read(_CHUNK_SIZE)
            if not chunk:
                return
            yield chunk


# --------------------------------------------------------------------------
# Install-result marker, read back at the next app start
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class InstallSucceeded:
    pass


@dataclass(frozen=True)
class InstallFailed:
    code: int


@dataclass(frozen=True)
class InstallCancelled:
    """The user themself declined the UAC prompt (Windows code 1223) - not
    a failure, just a "try again" situation."""


@dataclass(frozen=True)
class InstallHashMismatch:
    """The installer's hash, rechecked by the watcher script immediately
    before running it, no longer matched - the file was tampered with on
    disk after updater.py's own SHA256 check (see PROJECT_PLAN.md's
    TODO(production) on this residual risk). Treated as a security event,
    same tier as a bad manifest signature."""


@dataclass(frozen=True)
class InstallTimedOut:
    """The watcher gave up waiting (~2 minutes) for this process to exit -
    not a security event, just "didn't happen"."""


InstallResult = (
    InstallSucceeded | InstallFailed | InstallCancelled | InstallHashMismatch | InstallTimedOut
)


def install_result_message(result: InstallResult) -> str | None:
    """Human-readable text for ``result``, or ``None`` if nothing needs
    telling the user - a successful install already restarted the app, so
    there's nothing to show for it."""
    if isinstance(result, InstallSucceeded):
        return None
    if isinstance(result, InstallHashMismatch):
        return "Обнаружена подмена установочного файла - обновление отменено."
    if isinstance(result, InstallTimedOut):
        return "Не удалось начать установку обновления - попробуйте ещё раз."
    if isinstance(result, InstallCancelled):
        return "Обновление отменено."
    return f"Установка обновления завершилась с ошибкой (код {result.code})."


def consume_install_result(update_dir: Path) -> InstallResult | None:
    """Reads and consumes ``install_result.txt`` left by the watcher script
    (see :func:`spawn_update_watcher`), and removes ``update_dir`` entirely -
    the downloaded installer (~100-150 MB) otherwise never gets freed.
    Returns ``None`` if no update was attempted since the last read.

    Cleanup runs even when no marker is present (project plan, stage 8Д.3):
    a crash between download and watcher spawn, or a watcher that died
    before writing anything, used to leave the installer in ``update_dir``
    forever, since the old code returned before ever reaching ``rmtree``.
    Safe to do unconditionally - this function only ever runs once, at GUI
    startup before ``QApplication`` is even constructed (see
    ``app/gui/__main__.py``), strictly before any download in this process
    could be touching the same directory.

    Cleanup failure (e.g. the watcher script hasn't fully exited yet) must
    never block app startup - logged and left for the next time this runs.
    """
    if not update_dir.exists():
        return None

    marker = update_dir / "install_result.txt"
    content = marker.read_text(encoding="utf-8").strip() if marker.exists() else None

    trace = update_dir / "trace.txt"
    if trace.exists():
        for line in trace.read_text(encoding="utf-8", errors="replace").splitlines():
            logger.info("watcher trace: %s", line)

    try:
        shutil.rmtree(update_dir)
    except OSError as exc:
        logger.warning(
            "Could not remove %s after reading the install marker (%s) - will retry later.",
            update_dir,
            exc,
        )

    if content is None:
        return None

    if content == "HASHFAIL":
        logger.error(
            "SECURITY EVENT: the update watcher's pre-install hash check failed - the "
            "downloaded installer may have been tampered with on disk."
        )
        return InstallHashMismatch()
    if content == "TIMEOUT":
        logger.warning("Update watcher gave up waiting for the app to exit before installing.")
        return InstallTimedOut()

    try:
        code = int(content)
    except ValueError:
        logger.warning("Unrecognised install_result.txt content %r - ignoring.", content)
        return None
    if code == 0:
        return InstallSucceeded()
    if code == _ERROR_CANCELLED:
        return InstallCancelled()
    return InstallFailed(code=code)


# --------------------------------------------------------------------------
# The detached cmd.exe watcher
# --------------------------------------------------------------------------


def _watcher_script(
    own_pid: int, installer_path: Path, sha256: str, current_exe_path: Path, update_dir: Path
) -> str:
    # A bare digit right before ">" is a file-descriptor number to cmd.exe,
    # not literal text - "echo 0>file" redirects fd 0 (stdin) instead of
    # writing "0" into the file, so a numeric %RC% never round-trips (and
    # 1223 would silently become "122" - the last digit is what gets taken
    # as the descriptor). Wrapping in "(...)" puts a ")" before ">",
    # sidestepping the fd-parse entirely. Found via a live acceptance run
    # (project plan, stage 8Д.3) where install_result.txt came back empty.
    marker = update_dir / "install_result.txt"
    # Not deleted by this script (only wait_and_install.bat self-deletes) -
    # consume_install_result() reads it into the app log and removes it
    # along with the rest of update_dir. Without this, a watcher that dies
    # partway through (stage 8Д.3's original bug) leaves no trace at all.
    trace = update_dir / "trace.txt"
    return (
        f'(echo [wait] start)>> "{trace}"\n'
        "set COUNT=0\n"
        ":wait\n"
        f'tasklist /FI "PID eq {own_pid}" /NH 2>NUL | find /I "KDDesk.exe" >NUL\n'
        "if not errorlevel 1 (\n"
        "  set /a COUNT+=1\n"
        f"  if %COUNT% GEQ {_WAIT_ITERATIONS} goto timeout\n"
        "  ping -n 2 127.0.0.1 >NUL\n"
        "  goto wait\n"
        ")\n"
        f'(echo [wait] exited after %COUNT% iterations)>> "{trace}"\n'
        "set ACTUAL=\n"
        f'for /f "skip=1 delims=" %%A in (\'certutil -hashfile "{installer_path}" SHA256\') do (\n'
        '  if not defined ACTUAL set "ACTUAL=%%A"\n'
        ")\n"
        'set "ACTUAL=%ACTUAL: =%"\n'
        f'(echo [hash] actual=%ACTUAL% expected={sha256})>> "{trace}"\n'
        f'if /I not "%ACTUAL%"=="{sha256}" goto hashfail\n'
        f'"{installer_path}" /SILENT /KDDESKRESTART=1\n'
        "set RC=%errorlevel%\n"
        f'(echo [install] exit code %RC%)>> "{trace}"\n'
        f'(echo %RC%)> "{marker}"\n'
        f'if not "%RC%"=="0" start "" "{current_exe_path}"\n'
        f'(echo [exit] branch=success)>> "{trace}"\n'
        '(goto) 2>nul & del "%~f0"\n'
        ":hashfail\n"
        f'(echo HASHFAIL)> "{marker}"\n'
        f'(echo [exit] branch=hashfail)>> "{trace}"\n'
        f'start "" "{current_exe_path}"\n'
        '(goto) 2>nul & del "%~f0"\n'
        ":timeout\n"
        f'(echo TIMEOUT)> "{marker}"\n'
        f'(echo [exit] branch=timeout)>> "{trace}"\n'
        '(goto) 2>nul & del "%~f0"\n'
    )


def spawn_update_watcher(installer_path: Path, sha256: str, update_dir: Path | None = None) -> Path:
    """Writes and launches the detached ``cmd.exe`` watcher (project plan,
    stage 8Д.1) that waits for this process to exit, re-verifies the
    installer's hash, then runs it silently and restarts the app. Returns
    the ``update_dir`` used, so the caller can watch for the watcher's
    ``trace.txt`` confirmation (see :func:`wait_for_watcher_confirmation`).

    A Python process (even a freshly spawned second copy of ``KDDesk.exe``)
    can't do this waiting itself - it would hold its own ``.exe`` file open
    for as long as it runs, which is exactly the file the installer needs to
    overwrite. ``cmd.exe`` has no such lock on that file.

    Synchronous and side-effect-only (write a file, ``Popen``) - safe to
    call from the background asyncio thread. It is the caller's
    responsibility (``MainWindow``, on the GUI thread) to call
    ``QApplication.quit()`` afterwards, and only once the watcher has
    confirmed it's actually running - this function never calls ``quit()``
    itself (see :class:`Updater`.spawn_watcher).
    """
    update_dir = update_dir if update_dir is not None else update_download_dir()
    update_dir.mkdir(parents=True, exist_ok=True)
    script_path = update_dir / "wait_and_install.bat"
    script_path.write_text(
        _watcher_script(
            own_pid=os.getpid(),
            installer_path=installer_path,
            sha256=sha256,
            current_exe_path=Path(sys.executable),
            update_dir=update_dir,
        ),
        encoding="utf-8",
    )
    logger.info("Launching update watcher: %s", script_path)
    # DETACHED_PROCESS used to leave the child with no console at all; a
    # live acceptance run (project plan, stage 8Д.3) found cmd.exe dead
    # inside the wait loop, never reaching certutil, with the manually-run
    # copy of the exact same script working fine - CREATE_NO_WINDOW gives
    # the child its own hidden console instead, which console utilities
    # (tasklist, find, ping, certutil) can rely on being there.
    # CREATE_NEW_PROCESS_GROUP is kept - harmless alongside CREATE_NO_WINDOW,
    # and keeps the watcher from reacting to console control events sent to
    # this process's own group.
    proc = subprocess.Popen(
        ["cmd.exe", "/d", "/c", str(script_path)],
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
    )
    logger.info("Update watcher launched (cmd.exe PID %d).", proc.pid)
    return update_dir


_WATCHER_CONFIRM_TIMEOUT = 3.0
_WATCHER_CONFIRM_POLL_INTERVAL = 0.1


class WatcherNotConfirmed(Exception):
    """Raised when the detached watcher never wrote the first line of
    ``trace.txt`` within :data:`_WATCHER_CONFIRM_TIMEOUT` of being
    launched (project plan, stage 8Д.3). ``CREATE_NO_WINDOW`` in
    :func:`spawn_update_watcher` is a hypothesis about why the watcher used
    to die silently, not a proven fix - if it's wrong, the caller must not
    call ``QApplication.quit()`` regardless, or the machine goes dark with
    no update actually in progress, same as the incident this guards
    against."""


async def wait_for_watcher_confirmation(update_dir: Path, timeout: float | None = None) -> bool:
    """Polls (without blocking the event loop) for the watcher's first
    ``trace.txt`` line, proving the detached ``cmd.exe`` actually started
    running rather than dying immediately.

    ``timeout`` defaults to the module-level constant read at call time
    (not bound as a default-argument value) so tests can shrink it via
    ``monkeypatch`` without needing to thread it through every caller."""
    if timeout is None:
        timeout = _WATCHER_CONFIRM_TIMEOUT
    trace = update_dir / "trace.txt"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if trace.exists() and trace.stat().st_size > 0:
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(_WATCHER_CONFIRM_POLL_INTERVAL)


# --------------------------------------------------------------------------
# Async wiring - lives on AsyncBridge, same idiom as HostSession
# --------------------------------------------------------------------------

CheckCallback = Callable[[CheckOutcome], None]


class Updater:
    """Background periodic check + on-demand download/install, driven from
    ``app/gui/__main__.py`` on the ``AsyncBridge`` background thread (see
    that module's docstring for why network work never runs on the Qt
    thread). ``on_check_result`` is invoked from the background thread -
    the GUI layer must marshal it into a Qt signal, the same cross-thread
    pattern ``HostSession.on_status_change`` already uses.
    """

    def __init__(
        self,
        own_version: str,
        trusted_keys: Sequence[str],
        state_directory: Path | None = None,
        check_interval: float = 1800.0,
        initial_delay: float = 30.0,
    ) -> None:
        self._own_version = own_version
        self._trusted_keys = load_trusted_keys(trusted_keys)
        self._state_directory = (
            state_directory if state_directory is not None else kddesk_data_dir()
        )
        self._check_interval = check_interval
        self._initial_delay = initial_delay
        # "Позже" (project plan, stage 8Д.1) - deliberately in-memory only,
        # never persisted (see UpdateState's docstring above): a restart
        # must ask again.
        self.deferred_version: str | None = None
        self.on_check_result: CheckCallback | None = None

    async def run_forever(self) -> None:
        logger.info(
            "Update checker starting (initial delay %.0fs, interval %.0fs).",
            self._initial_delay,
            self._check_interval,
        )
        await asyncio.sleep(self._initial_delay)
        while True:
            await self._check_once()
            await asyncio.sleep(self._check_interval)

    async def _check_once(self) -> None:
        logger.info("Checking for update (own_version=%s).", self._own_version)
        outcome = await asyncio.to_thread(
            check_for_update,
            lambda: _fetch_manifest_bytes(MANIFEST_URL),
            self._own_version,
            self.deferred_version,
            self._trusted_keys,
        )
        if self.on_check_result is not None:
            self.on_check_result(outcome)

    async def download(
        self, manifest: UpdateManifest, on_progress: ProgressCallback | None = None
    ) -> Path:
        """``on_progress`` (if given) is invoked from the background thread
        this runs on (``asyncio.to_thread``), same as ``on_check_result`` -
        the GUI layer must marshal it into a Qt signal rather than touching
        widgets from it directly."""
        return await asyncio.to_thread(
            download_installer,
            _fetch_installer_stream,
            manifest,
            update_download_dir(),
            on_progress,
        )

    async def spawn_watcher(self, installer_path: Path, sha256: str, target_version: str) -> None:
        """Writes the watcher script, launches it, and waits for it to
        confirm it's actually running before returning - never calls
        ``QApplication.quit()`` itself (see :func:`spawn_update_watcher`'s
        docstring for why that has to stay on the GUI thread), but the
        caller must not call it either unless this coroutine returns
        without raising (project plan, stage 8Д.3 - see
        :class:`WatcherNotConfirmed`).

        Writes the cross-restart pending-update marker before attempting to
        launch the watcher, and removes it again on any failure path here -
        it must only survive to the next start if the watcher was actually
        launched and confirmed, and this process then never came back up.
        """
        await asyncio.to_thread(write_update_pending_marker, target_version)
        try:
            update_dir = await asyncio.to_thread(spawn_update_watcher, installer_path, sha256)
        except Exception:
            await asyncio.to_thread(clear_update_pending_marker)
            raise
        confirmed = await wait_for_watcher_confirmation(update_dir)
        if not confirmed:
            await asyncio.to_thread(clear_update_pending_marker)
            raise WatcherNotConfirmed(
                "Наблюдатель обновления не подтвердил запуск - обновление не выполнено."
            )
