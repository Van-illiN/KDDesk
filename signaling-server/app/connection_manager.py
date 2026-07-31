"""WebSocket connection management for signaling."""

import contextlib
import logging

from fastapi import WebSocket
from protocol import SignalingMessage

logger = logging.getLogger(__name__)


def _fingerprints_compatible(existing: str | None, new: str | None) -> bool:
    """Whether a new registration under a live device_id is the same
    device reconnecting (project plan, stage 8А) rather than a different
    device trying to grab it.

    ``existing is None`` (no fingerprint on record - an old, pre-8А client,
    or one that raced this check before ever sending one) is treated as
    compatible with anything: there's no cryptographic basis to say the new
    connection *isn't* the same device, and rejecting here would break the
    ordinary "upgraded from an old client version" transition. Once a
    fingerprint *is* on record, only an exact match is compatible - this is
    the actual protection: a live ID under a known key can no longer be
    silently evicted by a connection with a different (or absent) one.
    """
    return existing is None or existing == new


class ConnectionManager:
    """Tracks connected devices and relays messages between them.

    Registration and the WebSocket connection are one and the same here:
    a device is "online" for exactly as long as its ``/ws/{device_id}``
    connection stays open.
    """

    def __init__(self) -> None:
        self._connections: dict[str, WebSocket] = {}
        self._fingerprints: dict[str, str | None] = {}

    async def register(
        self, device_id: str, websocket: WebSocket, public_key_fingerprint: str | None
    ) -> bool:
        """Register ``websocket`` under ``device_id``.

        If another connection is already registered under the same
        device_id, it's the same device reconnecting (project plan, stage
        6A) only if the fingerprints are compatible - see
        :func:`_fingerprints_compatible` - in which case it's closed first,
        same as always. Otherwise registration is refused entirely: returns
        ``False`` without touching the existing connection at all, so the
        caller (``websocket_endpoint``) can reject the *new* one instead
        (project plan, stage 8А - a live device_id is no longer up for
        grabs by anyone who happens to connect first).

        Replacement is atomic with respect to the event loop (project plan,
        stage 9З): the new socket goes into ``_connections`` *before*
        ``existing.close()`` is awaited, never after. That await is a
        suspension point, and the socket it closes is exactly the one whose
        handler is parked in ``websocket_endpoint``'s ``finally:
        unregister(...)``. With the old ordering that handler woke up to find
        itself still on record, walked straight past :meth:`unregister`'s
        identity guard and popped the entry - the device went offline for the
        duration of the close, and anything relayed through :meth:`send_to` in
        that window came back PEER_UNAVAILABLE even though it was connected and
        registered. Writing first makes the guard effective from the first
        moment it can possibly be consulted.

        # TODO(этап 8Б / production): the fingerprint isn't verified by a
        # signature/challenge yet - an attacker who somehow learned another
        # device's public key fingerprint could still claim it here. Full
        # proof-of-key-ownership arrives with the trust mechanism (stage
        # 8Б); this stage only stops the *silent, no-questions-asked*
        # takeover that existed before it.
        """
        existing = self._connections.get(device_id)
        if existing is not None:
            existing_fingerprint = self._fingerprints.get(device_id)
            if not _fingerprints_compatible(existing_fingerprint, public_key_fingerprint):
                return False
            logger.warning(
                "Replacing existing connection for device %s (evicting peer %s)",
                device_id,
                getattr(existing, "client", None),
            )
        self._connections[device_id] = websocket
        self._fingerprints[device_id] = public_key_fingerprint
        logger.info("Registered device %s (%d online)", device_id, len(self._connections))
        if existing is not None:
            # Suppressed: closing an already-dead socket can raise, and this
            # registration has already succeeded - the new connection is live
            # and the old one is gone either way. Letting the exception out
            # here would abort websocket_endpoint *after* the swap, taking the
            # new connection down with it.
            with contextlib.suppress(Exception):
                await existing.close()
        return True

    def unregister(self, device_id: str, websocket: WebSocket) -> None:
        """Remove ``device_id``'s registration - but only if ``websocket`` is
        still the one on record.

        This guard matters when the same device reconnects (project plan,
        stage 6A/8А): :meth:`register` replaces the old connection with the
        new one, and the *old* connection's handler then runs its own
        ``finally: unregister(...)`` on its way out. Without the identity
        check that late unregister would wipe out the *new* connection's
        registration (last-writer-wins, backwards) - the device would look
        offline to everyone even though it's connected and thinks it's
        registered. Popping only when the stored socket is this exact one
        makes a stale teardown a no-op.
        """
        if self._connections.get(device_id) is not websocket:
            return
        self._connections.pop(device_id, None)
        self._fingerprints.pop(device_id, None)
        logger.info("Unregistered device %s (%d online)", device_id, len(self._connections))

    def is_online(self, device_id: str) -> bool:
        return device_id in self._connections

    async def send_to(self, device_id: str, message: SignalingMessage) -> bool:
        """Send ``message`` to ``device_id``. Returns False if it's offline."""
        websocket = self._connections.get(device_id)
        if websocket is None:
            # Logged (project plan, stage 9З): the caller turns this into a
            # PEER_UNAVAILABLE, which used to be the *only* trace of a message
            # being dropped - and said nothing about which device was missing.
            logger.info("Dropping %s for offline device %s", message.type.value, device_id)
            return False
        await websocket.send_text(message.model_dump_json())
        return True
