"""Per-user KDDesk data directory (project plan, stage 8А).

Shared by ``logging_config.py`` (the "logs" subfolder) and ``identity.py``
(``identity.json``/``identity_key.pem`` directly under this root), so both
agree on the platform-specific base path without duplicating it.
"""

import os
import sys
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
