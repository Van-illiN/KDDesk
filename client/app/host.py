"""KDDesk host: console entry point (debug path - see app/gui for the
full GUI, which uses the same HostSession under the hood).

Registers with the signaling server under a device_id and waits for a
controller to connect. If --allow-control is set, also accepts mouse/
keyboard input from the controller and replays it locally (see app/input/).

--password is required (project plan, stage 5) - it's never sent over the
network, only used to derive an HMAC that proves both sides agree on it
(see app/webrtc/verification.py). Unlike the GUI, this console entry point
has no way to show a non-blocking confirmation popup (input() would block
the event loop), so it always accepts offers as soon as the password check
passes - there is no manual "allow this connection?" step here.

Usage:
    python -m app.host --server ws://127.0.0.1:8000 --password XXXX \\
        [--device-id XXXXXX] [--allow-control]
"""

import argparse
import asyncio
import logging

from app.identity import load_or_create_identity
from app.webrtc.host_session import HostSession

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("host")


def _on_status_change(status: str, detail: str | None) -> None:
    if status == "connected":
        logger.info("Controller connected: %s", detail)
    else:
        logger.info("Waiting for a controller.")


async def run_host(
    server: str,
    device_id: str,
    password: str,
    allow_control: bool,
    public_key_fingerprint: str | None = None,
) -> None:
    session = HostSession(server, device_id, password, public_key_fingerprint)
    session.allow_control = allow_control
    # No UI here to show the confirmation popup - see the module docstring
    # for why the console path always accepts (password-gated) connections.
    session.require_confirmation = False
    session.on_status_change = _on_status_change

    await session.start()
    print(
        f"Твой ID: {device_id}  (дай его тому, кто хочет посмотреть на твой экран)",
        flush=True,
    )
    if not allow_control:
        logger.info("Remote control is disabled (pass --allow-control to enable it).")

    logger.info("Host running, waiting for a controller. Press Ctrl+C to stop.")
    try:
        await asyncio.Event().wait()
    finally:
        await session.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="KDDesk host (screen sharer)")
    parser.add_argument("--server", default="ws://127.0.0.1:8000", help="Signaling server URL")
    parser.add_argument(
        "--device-id", default=None, help="Device ID to register as (default: auto-generated)"
    )
    parser.add_argument(
        "--allow-control",
        action="store_true",
        default=False,
        help="Allow the controller to move the mouse/type on this machine (off by default)",
    )
    parser.add_argument(
        "--password",
        required=True,
        help="Access password - never sent over the network, only used to verify the "
        "connection (see app/webrtc/verification.py)",
    )
    args = parser.parse_args()
    # Same persistent identity as the GUI (project plan, stage 8А) - the
    # console path is a debug tool, not a different registration scheme.
    # --device-id still overrides the ID for testing; the keypair
    # underneath is the same persisted one either way.
    identity = load_or_create_identity()
    device_id = args.device_id or identity.device_id

    try:
        asyncio.run(
            run_host(
                args.server, device_id, args.password, args.allow_control, identity.fingerprint()
            )
        )
    except KeyboardInterrupt:
        logger.info("Stopped by user.")


if __name__ == "__main__":
    main()
