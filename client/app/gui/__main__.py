"""KDDesk GUI entry point.

Usage:
    python -m app.gui

Shows a start screen to pick a mode ("share my screen" / "connect to
someone"); everything else is mouse-driven from there. See
app/gui/main_window.py for how the screens fit together.
"""

import dataclasses
import logging
import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from app.config import load_client_config
from app.gui.async_bridge import AsyncBridge
from app.gui.main_window import MainWindow
from app.identity import load_or_create_identity
from app.logging_config import configure_logging

logger = logging.getLogger(__name__)


def main() -> None:
    log_file = configure_logging()
    logger.info("KDDesk GUI starting (log file: %s)", log_file)

    # Read before the QApplication even exists (project plan, stage 7Г) - an
    # invalid KDDESK_SERVER is a developer mistake, and load_client_config()
    # already logged it by the time it raises SystemExit, so there's nothing
    # useful a GUI window could add.
    config = load_client_config()

    # Loaded once for the whole run (project plan, stage 8А) - the same
    # stable device ID/key on every screen, not a fresh random one each
    # time. KDDESK_DEVICE_ID overrides just the ID (never written to disk);
    # the keypair underneath is still the persisted one either way.
    identity = load_or_create_identity()
    if config.device_id is not None:
        identity = dataclasses.replace(identity, device_id=config.device_id)

    app = QApplication(sys.argv)

    # Qt's event loop doesn't check for POSIX signals on its own; without
    # this timer periodically handing control back to the interpreter,
    # Ctrl+C in the terminal would never be noticed while a window is open.
    signal_timer = QTimer()
    signal_timer.timeout.connect(lambda: None)
    signal_timer.start(200)

    # All WebRTC/signaling work runs on this background thread, not the Qt
    # thread (project plan, stage 7Ф) - see app/gui/async_bridge.py's
    # docstring for why (a frozen GUI thread used to be able to kill an
    # active session).
    bridge = AsyncBridge()
    app.aboutToQuit.connect(bridge.stop)

    window = MainWindow(bridge, config, identity)
    window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
