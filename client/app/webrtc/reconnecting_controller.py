"""Wraps ControllerSession with automatic reconnect after a connection that
was already established (verified) later drops.

aiortc's ``RTCPeerConnection`` cannot be reused after ``close()`` - a
reconnect attempt means building an entirely new ``ControllerSession``
(new pc, new DataChannels, new offer/answer). That's why this lives one
level above ``ControllerSession`` rather than inside it: mixing "how one
connection attempt works" with "what to do when it dies and we want
another one" into a single class would make both harder to follow.
"""

import asyncio
import logging
from collections.abc import Callable

from aiortc.mediastreams import MediaStreamTrack

from app.identity import DeviceIdentity
from app.webrtc.controller_session import ControllerSession, PasswordCallback
from app.webrtc.signaling_hub import SignalingHub

logger = logging.getLogger(__name__)

# Seconds to wait before each reconnect attempt (exponential backoff).
# len() is also the maximum number of attempts (project plan, stage 6A).
_RECONNECT_BACKOFFS = (2.0, 4.0, 8.0)

# Status values passed to ReconnectingController.on_status_change, in
# addition to everything ControllerSession.on_status_change can already
# produce (connecting/pending/verifying/connected/failed - see that class):
#   "reconnecting" - a previously-verified connection dropped and a new
#                    attempt is scheduled (message says which attempt/of how many)
StatusCallback = Callable[[str, str], None]


class ReconnectingController:
    """Owns a sequence of ``ControllerSession`` attempts to the same host.

    Only reconnects if the connection had reached "connected" at least once
    before failing - a failed *first* attempt (wrong password, host
    declined, peer_unavailable, ...) is a deliberate outcome, not a drop,
    and retrying it automatically would silently defeat the host's decline
    and hammer the signaling server's rate limiter for no reason. Also
    skipped when ``ControllerSession.host_ended_session`` is set (stage 6A
    bugfix) - the host pressing "Остановить" closes the pc too, which looks
    identical to a real drop unless the controller was told otherwise (see
    SessionEndMessage, shared/protocol.py) - reconnecting into a session the
    host just ended on purpose would be pointless and confusing. Same for
    ``ControllerSession.auth_failed`` (project plan, stage 8Е) - a wrong-
    password lockout or a failed trust check is a refusal, not a drop, and
    won't resolve itself within a few seconds' backoff; without this guard,
    a trusted device whose key changed (or that ran out of password
    attempts) mid-reconnect would loop forever, retrying an outcome that
    can't change on its own.

    ``on_track`` is called with the *current* ``ControllerSession`` and the
    track on every successful (re)connect - callers need the session to
    read ``session.input_channel`` for a fresh viewer window each time,
    since the old DataChannel dies with the old pc.

    # TODO(ux): if the host has "confirm connections" enabled, every
    # reconnect attempt shows its popup again - there's no trust-token
    # mechanism to skip it for a peer that was already accepted moments
    # ago. Acceptable for this MVP-level policy; revisit if reconnects turn
    # out to be frequent enough that this becomes annoying in practice.
    """

    def __init__(
        self,
        hub: SignalingHub,
        identity: DeviceIdentity,
        target_id: str,
        password: str | None,
    ) -> None:
        # Project plan, stage 9З: the process's single signaling connection,
        # passed straight through to every attempt. Taking a hub rather than a
        # server URL is deliberate - there is nothing here to build a second
        # connection out of, so no future edit can silently give an attempt
        # its own socket under the same device_id.
        self._hub = hub
        self._identity = identity
        self._target_id = target_id
        self._password = password

        self.on_status_change: StatusCallback | None = None
        self.on_track: Callable[[ControllerSession, MediaStreamTrack], None] | None = None
        # Project plan, stage 8Е - forwarded to each ControllerSession
        # _connect_once() builds, same as on_status_change/on_track.
        self.on_password_required: PasswordCallback | None = None

        self._session: ControllerSession | None = None
        self._ever_connected = False
        self._attempt = 0
        self._closing = False

    def _set_status(self, status: str, message: str) -> None:
        if self.on_status_change is not None:
            self.on_status_change(status, message)

    async def start(self) -> None:
        await self._connect_once()

    async def _connect_once(self) -> None:
        session = ControllerSession(
            self._hub.server,
            self._identity,
            self._target_id,
            self._password,
            hub=self._hub,
        )
        self._session = session

        def on_status_change(status: str, message: str) -> None:
            if session is not self._session:
                return  # stale callback from a session we've already replaced
            if status == "connected":
                self._ever_connected = True
                self._attempt = 0
            should_reconnect = (
                status == "failed"
                and self._ever_connected
                and not self._closing
                and not session.host_ended_session
                and not session.auth_failed
            )
            if should_reconnect:
                asyncio.ensure_future(self._reconnect())
                return  # our own "reconnecting" status replaces the raw "failed" one
            self._set_status(status, message)

        def on_track(track: MediaStreamTrack) -> None:
            if session is not self._session:
                return
            if self.on_track is not None:
                self.on_track(session, track)

        session.on_status_change = on_status_change
        session.on_track = on_track
        session.on_password_required = self.on_password_required
        await session.start()

    async def _reconnect(self) -> None:
        if self._attempt >= len(_RECONNECT_BACKOFFS):
            self._set_status("failed", "Соединение не удалось установить.")
            return
        delay = _RECONNECT_BACKOFFS[self._attempt]
        self._attempt += 1
        self._set_status(
            "reconnecting",
            f"Переподключение... (попытка {self._attempt} из {len(_RECONNECT_BACKOFFS)})",
        )
        await asyncio.sleep(delay)
        if self._closing:
            return
        await self._connect_once()

    async def close(self) -> None:
        """Stop reconnecting and close whatever session is currently active."""
        self._closing = True
        if self._session is not None:
            await self._session.stop()
            self._session = None
