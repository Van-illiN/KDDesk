"""KDDesk controller: console entry point (debug path - see app/gui for
the full GUI, which uses the same ControllerSession under the hood).

Registers with the signaling server under its own device_id, then initiates
the WebRTC connection to --target-id (the host's device_id). Shows the
host's screen in a PySide6 window and forwards mouse/keyboard input from
that window back to the host over a WebRTC DataChannel (see
app/gui/viewer_window.py and app/webrtc/controller_session.py).

--password is required (project plan, stage 5) and must match the host's -
it's never sent over the network, only used to derive an HMAC exchanged
over a dedicated "auth" DataChannel (see app/webrtc/verification.py). If it
doesn't match, the connection is dropped with a deliberately vague error
(so a wrong-password attempt can't tell whether the password or something
else failed).

This console entry point uses ControllerSession directly and does NOT get
the automatic reconnect-after-drop behavior added in stage 6A (see
app/webrtc/reconnecting_controller.py, used by app/gui/connect_screen.py
instead) - a dropped connection here just ends the process, consistent
with this being the simpler, manually-rerun debug path.

Usage:
    python -m app.controller --server ws://127.0.0.1:8000 --target-id XXXXXX --password XXXX
"""

import argparse
import logging
import sys

from aiortc.mediastreams import MediaStreamTrack
from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication

from app.gui.async_bridge import AsyncBridge
from app.gui.viewer_window import ViewerWindow
from app.identity import load_or_create_identity
from app.webrtc.controller_session import ControllerSession

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("controller")

_STOP_TIMEOUT_SECONDS = 5.0


class _SessionRelay(QObject):
    """Re-emits ControllerSession's plain-callable callbacks (invoked from
    AsyncBridge's background thread) as Qt signals, so the connected slots
    below always run on the GUI thread - the same pattern app/gui/*_screen.py
    uses (project plan, stage 7Ф)."""

    status_changed = Signal(str, str)
    track_received = Signal(object)


def main() -> None:
    parser = argparse.ArgumentParser(description="KDDesk controller (viewer)")
    parser.add_argument("--server", default="ws://127.0.0.1:8000", help="Signaling server URL")
    parser.add_argument(
        "--device-id", default=None, help="Device ID to register as (default: auto-generated)"
    )
    parser.add_argument("--target-id", required=True, help="Device ID of the host to connect to")
    parser.add_argument(
        "--password",
        required=True,
        help="Access password - must match the host's (see app/webrtc/verification.py)",
    )
    args = parser.parse_args()
    # Same persistent identity as the GUI (project plan, stage 8А) - see
    # app/host.py's console entry point for the same reasoning.
    identity = load_or_create_identity()
    device_id = args.device_id or identity.device_id

    app = QApplication(sys.argv)

    # Qt's event loop doesn't check for POSIX signals on its own; without
    # this timer periodically handing control back to the interpreter,
    # Ctrl+C in the terminal would never be noticed while the window is open.
    signal_timer = QTimer()
    signal_timer.timeout.connect(lambda: None)
    signal_timer.start(200)

    bridge = AsyncBridge()

    session = ControllerSession(
        args.server, device_id, args.target_id, args.password, identity.fingerprint()
    )
    window = ViewerWindow(bridge, session.input_channel, session.get_rtt)
    relay = _SessionRelay()

    def on_status_change(status: str, message: str) -> None:
        logger.info("[%s] %s", status, message)
        if status == "failed":
            app.quit()

    def on_track(track: MediaStreamTrack) -> None:
        window.start_consuming(track)
        window.show()

    relay.status_changed.connect(on_status_change)
    relay.track_received.connect(on_track)
    session.on_status_change = relay.status_changed.emit
    session.on_track = relay.track_received.emit

    def on_about_to_quit() -> None:
        try:
            bridge.submit(session.stop()).result(timeout=_STOP_TIMEOUT_SECONDS)
        except Exception:
            logger.exception("Error while stopping the session")
        bridge.stop()

    app.aboutToQuit.connect(on_about_to_quit)

    bridge.submit(session.start())

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
