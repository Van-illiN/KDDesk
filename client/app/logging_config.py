"""Logging setup for the GUI.

Shared by the entry point (app/gui/__main__.py, which calls
:func:`configure_logging` first thing) and the start screen (which needs
:func:`log_directory` to open it for the user via the "Папка логов" button)
- kept in one small module so both agree on where the log file lives
without importing each other.
"""

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.paths import kddesk_data_dir

_LOG_MAX_BYTES = 1_000_000
_LOG_BACKUP_COUNT = 3
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def log_directory() -> Path:
    """Per-user directory the rotating log file lives in."""
    return kddesk_data_dir() / "logs"


def configure_logging() -> Path:
    """Set up console + rotating file logging (INFO level). Returns the log file path.

    Must be called before anything else logs - the GUI entry point does
    this as the very first thing in ``main()``.
    """
    directory = log_directory()
    directory.mkdir(parents=True, exist_ok=True)
    log_file = directory / "kddesk.log"

    formatter = logging.Formatter(_LOG_FORMAT)

    file_handler = RotatingFileHandler(
        log_file, maxBytes=_LOG_MAX_BYTES, backupCount=_LOG_BACKUP_COUNT, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)

    root = logging.getLogger()
    root.setLevel(logging.INFO)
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

    return log_file
