"""Logging setup for the GUI.

Shared by the entry point (app/gui/__main__.py, which calls
:func:`configure_logging` first thing) and the start screen (which needs
:func:`log_directory` to open it for the user via the "Папка логов" button)
- kept in one small module so both agree on where the log file lives
without importing each other.
"""

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.paths import kddesk_data_dir

logger = logging.getLogger(__name__)

_LOG_MAX_BYTES = 1_000_000
# Project plan, stage 9К: DEBUG logs every message on the auth/trust channels,
# which fills 1 MB in minutes rather than hours. At the default size the window
# an incident happened in would be rotated away long before the user got round
# to looking at the file - the point of turning DEBUG on at all.
_DEBUG_LOG_MAX_BYTES = 5_000_000
_LOG_BACKUP_COUNT = 3
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

_DEBUG_MARKER_NAME = "debug_logging"
_LOG_LEVEL_ENV_VAR = "KDDESK_LOG_LEVEL"


def log_directory() -> Path:
    """Per-user directory the rotating log file lives in."""
    return kddesk_data_dir() / "logs"


def debug_marker_path() -> Path:
    """The file whose mere existence turns on DEBUG logging.

    A file rather than only an environment variable because on the machines
    that actually need this, KDDesk starts from ``HKCU\\...\\Run`` (autostart),
    where there is no way to inject an env var without editing the registry.
    Creating an empty file in Explorer takes five seconds on any machine and
    needs no tooling. Only its existence is checked - the contents are never
    read, so "make a new text file and name it this" is enough.
    """
    return kddesk_data_dir() / _DEBUG_MARKER_NAME


def _debug_requested() -> bool:
    if debug_marker_path().exists():
        return True
    return os.environ.get(_LOG_LEVEL_ENV_VAR, "").strip().upper() == "DEBUG"


def configure_logging() -> Path:
    """Set up console + rotating file logging. Returns the log file path.

    INFO by default; DEBUG when :func:`debug_marker_path` exists or
    ``KDDESK_LOG_LEVEL=DEBUG`` is set (the env var being the convenience for
    running from a terminal). Must be called before anything else logs - the
    GUI entry point does this as the very first thing in ``main()``.
    """
    directory = log_directory()
    directory.mkdir(parents=True, exist_ok=True)
    log_file = directory / "kddesk.log"

    debug = _debug_requested()
    level = logging.DEBUG if debug else logging.INFO
    max_bytes = _DEBUG_LOG_MAX_BYTES if debug else _LOG_MAX_BYTES

    formatter = logging.Formatter(_LOG_FORMAT)

    file_handler = RotatingFileHandler(
        log_file, maxBytes=max_bytes, backupCount=_LOG_BACKUP_COUNT, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(level)
    root.addHandler(file_handler)

    # A windowed (console=False) frozen build has no real stdout/stderr -
    # PyInstaller sets both to None in that mode, and logging.StreamHandler
    # would raise trying to write to that. Only add a console handler when
    # one actually exists (running via "python -m app.gui" in a terminal,
    # or a onedir build with console=True for debugging - see kddesk.spec).
    if sys.stderr is not None:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        root.addHandler(console_handler)

    # First line in every log, deliberately: without it a log with no DEBUG
    # lines in it is ambiguous between "DEBUG never turned on" and "the events
    # we were looking for didn't happen" - and that distinction is the whole
    # reason someone was asked to send the file.
    logger.info(
        "Logging at %s (debug marker: %s, %s; rotating at %d bytes x %d backups)",
        logging.getLevelName(level),
        debug_marker_path(),
        "present" if debug_marker_path().exists() else "absent",
        max_bytes,
        _LOG_BACKUP_COUNT,
    )

    return log_file
