"""DEBUG tracing for the "auth" and "trust" DataChannels (project plan,
stage 9К).

Exists to make the stage 9И incident snappable live: the host logged two
"wrong password" lines while the controller logged nothing at all, and there
was no way to tell which messages actually crossed the wire, in which
direction, or whether one side was talking into a channel the other never
answered on.

**Never logs message contents, and must not be changed to.** These two
channels carry HMACs, Ed25519 signatures and values derived from the user's
password; the log file lives in ``%LOCALAPPDATA%`` and its whole purpose is
being emailed to a developer. Only the direction, the channel, the message
type and the payload size go in - enough to reconstruct the protocol
exchange, useless to anyone who intercepts the file. ``kind`` is passed in by
callers that have already parsed the message for their own reasons; when a
payload can't be parsed, the size alone is logged rather than any part of it.
"""

import logging
from typing import Literal

logger = logging.getLogger(__name__)

Direction = Literal["->", "<-"]


def trace_channel(
    direction: Direction, label: str, payload: str | bytes, kind: str | None = None
) -> None:
    """One line per message on a sensitive DataChannel. See the module
    docstring for what deliberately does not appear in it."""
    size = len(payload.encode("utf-8")) if isinstance(payload, str) else len(payload)
    logger.debug("%s %s: %s, %d bytes", direction, label, kind or "<unparsed>", size)
