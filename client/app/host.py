"""KDDesk host: console entry point (debug path - see app/gui for the
full GUI, which uses the same HostSession under the hood).

Registers with the signaling server under a device_id and waits for a
controller to connect. If --allow-control is set, also accepts mouse/
keyboard input from the controller and replays it locally (see app/input/).

--password is optional (project plan, stage 8Ж) - if omitted, a random one
is generated and printed at startup (recommended: this is exactly what the
GUI does too, see app/session_password.py). Passing one explicitly is a
debug/testing convenience only (a warning is logged when you do). Either
way it's never sent over the network, only used to derive an HMAC that
proves both sides agree on it (see app/webrtc/verification.py). Unlike the
GUI, this console entry point has no way to show a non-blocking
confirmation popup (input() would block the event loop), so it always
accepts password-verified offers as soon as the check passes - there is no
manual "allow this connection?" step here.
Trusted-device auto-connect (project plan, stage 8Б) works the same as in
the GUI, since it's driven entirely by HostSession/TrustStore - there's
just no "Подключения" screen here to grant trust in the first place, only
to read: use the GUI once to promote a device, this console path benefits
from that decision too (same on-disk TrustStore).

Usage:
    python -m app.host --server ws://127.0.0.1:8000 [--password XXXX] \\
        [--device-id XXXXXX] [--allow-control]
"""

import argparse
import asyncio
import dataclasses
import logging

from app.identity import DeviceIdentity, is_valid_device_id, load_or_create_identity
from app.session_password import generate_session_password
from app.trust import TrustStore
from app.webrtc.host_session import HostSession

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("host")


def _on_status_change(status: str, detail: str | None) -> None:
    if status in ("connected", "connected_trusted"):
        logger.info("Controller connected: %s", detail)
    else:
        logger.info("Waiting for a controller.")


async def run_host(
    server: str,
    identity: DeviceIdentity,
    trust_store: TrustStore,
    password: str,
    allow_control: bool,
) -> None:
    session = HostSession(server, identity, trust_store, password, session_password=password)
    session.allow_control = allow_control
    # No UI here to show the confirmation popup - see the module docstring
    # for why the console path always accepts (password-gated) connections.
    session.require_confirmation = False
    session.on_status_change = _on_status_change

    await session.start()
    print(
        f"Твой ID: {identity.device_id}  (дай его тому, кто хочет посмотреть на твой экран)",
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
        "--device-id",
        default=None,
        help="Device ID to register as (default: this machine's persisted ID)",
    )
    parser.add_argument(
        "--allow-control",
        action="store_true",
        default=False,
        help="Allow the controller to move the mouse/type on this machine (off by default)",
    )
    parser.add_argument(
        "--password",
        required=False,
        default=None,
        help="Access password - if omitted (recommended), a random one is generated "
        "and printed at startup. Passing this explicitly is a debug/testing "
        "convenience only (never sent over the network either way - see "
        "app/webrtc/verification.py)",
    )
    args = parser.parse_args()
    # Same persistent identity as the GUI (project plan, stage 8А) - the
    # console path is a debug tool, not a different registration scheme.
    # --device-id still overrides the ID for testing; the keypair
    # underneath is the same persisted one either way.
    identity = load_or_create_identity()
    if args.device_id is not None:
        if not is_valid_device_id(args.device_id):
            parser.error("--device-id must be exactly 9 digits with no leading zero")
        identity = dataclasses.replace(identity, device_id=args.device_id)
    trust_store = TrustStore()

    # Project plan, stage 8Ж: generated once here, before run_host() even
    # starts - same "once per process" rule as the GUI (see
    # app/gui/__main__.py's own generation call).
    if args.password is not None:
        logger.warning(
            "Using an explicitly provided --password - a debug/testing "
            "convenience only; a normal run should omit this flag and let "
            "one be generated."
        )
        session_password = args.password
    else:
        session_password = generate_session_password()
        print(f"Сгенерированный пароль для подключения: {session_password}", flush=True)

    try:
        asyncio.run(
            run_host(args.server, identity, trust_store, session_password, args.allow_control)
        )
    except KeyboardInterrupt:
        logger.info("Stopped by user.")


if __name__ == "__main__":
    main()
