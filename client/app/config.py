"""Environment-based configuration for the client (project plan, stage 7Г).

Plain stdlib (no new dependency), mirroring signaling-server/app/config.py's
pattern. Production users never see a server address or device ID field in
the GUI (project plan, stage 7Г) - the app decides both on its own; these
env vars exist purely as a developer/tester escape hatch (pointing at a
local signaling-server for LAN testing, reproducible device IDs in tests).
"""

import logging
import os
from dataclasses import dataclass

from app.identity import is_valid_device_id

logger = logging.getLogger(__name__)

DEFAULT_SIGNALING_SERVER = "wss://kddesk.su"

_ENV_SERVER = "KDDESK_SERVER"
_ENV_DEVICE_ID = "KDDESK_DEVICE_ID"


@dataclass(frozen=True)
class ClientConfig:
    """Snapshot of ``KDDESK_*`` client environment variables, read once at
    startup by the caller (see app/gui/__main__.py)."""

    signaling_server: str
    device_id: str | None  # None: no override - caller should generate_device_id()


def load_client_config() -> ClientConfig:
    """Read ``KDDESK_SERVER``/``KDDESK_DEVICE_ID`` from the environment.

    An invalid ``KDDESK_SERVER`` scheme, or a ``KDDESK_DEVICE_ID`` that
    doesn't match the stage 8А device-ID format, is a developer mistake
    (production users never set either at all) - both are logged and
    treated as fatal rather than silently falling back to a default, so a
    typo doesn't quietly reconnect the app to production instead of
    whatever the developer actually meant to test against.
    """
    server = os.environ.get(_ENV_SERVER, DEFAULT_SIGNALING_SERVER)
    if not (server.startswith("ws://") or server.startswith("wss://")):
        logger.error(
            "%s=%r must start with ws:// or wss:// - refusing to start.", _ENV_SERVER, server
        )
        raise SystemExit(1)

    device_id = os.environ.get(_ENV_DEVICE_ID) or None
    if device_id is not None and not is_valid_device_id(device_id):
        logger.error(
            "%s=%r must be exactly 9 digits with no leading zero - refusing to start.",
            _ENV_DEVICE_ID,
            device_id,
        )
        raise SystemExit(1)

    return ClientConfig(signaling_server=server, device_id=device_id)
