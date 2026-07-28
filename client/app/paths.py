"""Per-user KDDesk data directory (project plan, stage 8А).

Shared by ``logging_config.py`` (the "logs" subfolder) and ``identity.py``
(``identity.json``/``identity_key.pem`` directly under this root), so both
agree on the platform-specific base path without duplicating it.
"""

import os
import sys
import tempfile
from pathlib import Path


def kddesk_data_dir() -> Path:
    """Per-user KDDesk data directory root (e.g. ``%LOCALAPPDATA%\\KDDesk``
    on Windows) - callers append their own subdirectory/file names onto it.

    # TODO(prod): a couple of call sites don't justify adding the
    # ``platformdirs`` dependency - if more platform-specific paths show up
    # later, reconsider pulling it in instead of growing this by hand.
    """
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        base = os.environ.get("XDG_DATA_HOME")
        root = Path(base) if base else Path.home() / ".local" / "share"
    return root / "KDDesk"


def app_resource_path(*parts: str) -> Path:
    """Resolve a path to a bundled read-only resource (e.g. ``kddesk.ico``,
    see ``app/gui/tray.py``) - works identically whether running from
    source or from the PyInstaller-frozen ``.exe`` (project plan, stage
    8Г).

    ``sys._MEIPASS`` is set by PyInstaller for both onefile and onedir
    builds (onedir: the ``_internal`` directory next to the ``.exe`` -
    see ``kddesk.spec``, which puts matching ``datas=`` entries there).
    Read through ``getattr`` rather than ``sys._MEIPASS`` directly - the
    attribute only exists in a frozen build, so referencing it unconditionally
    would fail ``mypy --strict`` (attr-defined) when checked against a
    normal, unfrozen ``sys`` module.
    """
    meipass = getattr(sys, "_MEIPASS", None)
    base = Path(meipass) if meipass is not None else Path(__file__).resolve().parent.parent
    return base.joinpath(*parts)


def update_download_dir() -> Path:
    """Scratch directory for a downloaded installer (project plan, stage
    8Д.1) - ``tempfile.gettempdir()``, not ``kddesk_data_dir()``: the
    downloaded ``.exe`` is disposable (deleted once ``consume_install_result``
    reads it back, see ``app/updater.py``) and must never share a directory
    with persistent per-user data like identity/trust records.

    ``tempfile.gettempdir()`` rather than the raw ``%TEMP%`` environment
    variable - the former already handles the platform-specific fallbacks
    (and is what the rest of the standard library assumes), so there's no
    reason to re-derive them by hand here.
    """
    return Path(tempfile.gettempdir()) / "KDDesk-update"


def update_pending_marker_path() -> Path:
    """Marker recording an update that was launched but whose completion
    was never observed by this process (project plan, stage 8Д.3) - crash,
    forced shutdown, or a watcher that never got to write
    ``install_result.txt`` (see ``app/updater.py``). Lives under
    ``kddesk_data_dir()``, not ``update_download_dir()``: it must survive
    independently of the disposable ``%TEMP%`` scratch directory that
    ``install_result.txt`` itself lives in and that gets removed on every
    startup regardless of outcome (see ``consume_install_result``)."""
    return kddesk_data_dir() / "update_pending.json"
