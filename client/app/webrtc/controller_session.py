"""Reusable controller-side WebRTC session.

Connects to the signaling server and calls a host by device_id, exposing
the incoming video track and the outgoing input DataChannel. This is the
same logic that used to be inline in app/controller.py - it now lives here
so both the console entry point (app/controller.py) and the GUI
(app/gui/connect_screen.py) can use it without duplicating the connection/
negotiation code.
"""

import asyncio
import logging
import time
from collections.abc import Callable

import websockets
from aiortc import (
    InvalidStateError,
    RTCConfiguration,
    RTCDataChannel,
    RTCPeerConnection,
    RTCSessionDescription,
)
from aiortc.mediastreams import MediaStreamTrack
from protocol import (
    AuthMessage,
    ConnectDeclinedPayload,
    ErrorPayload,
    MessageType,
    SDPPayload,
    SessionEndMessage,
    SignalingMessage,
)
from pydantic import ValidationError

from app.webrtc.ice_config import build_rtc_configuration
from app.webrtc.input_channel import InputChannel
from app.webrtc.signaling import RegistrationRejected, SignalingClient
from app.webrtc.verification import build_auth_message, extract_fingerprint, verify_auth_message

logger = logging.getLogger(__name__)

_AUTH_TIMEOUT = 10.0
_PING_TIMEOUT = 2.0

_DECLINE_MESSAGES = {
    "declined": "Хост отклонил подключение.",
    "timeout": "Хост не подтвердил подключение вовремя.",
    "busy": "Хост уже занят другим подключением.",
}

# Status values passed to ControllerSession.on_status_change(status, message):
#   "connecting" - offer sent, waiting for the host's answer
#   "pending"    - host is showing its confirmation popup
#   "verifying"  - WebRTC connected, checking the password-derived E2EE handshake
#   "connected"  - verification passed, video track handed to on_track
#   "failed"     - could not connect, or was declined/timed out/rejected
#                  (message explains why, human-readable, deliberately vague
#                  about *which* side of the password check failed)
StatusCallback = Callable[[str, str], None]


class ControllerSession:
    """Owns one controller-side WebRTC connection attempt to a single host.

    The ``RTCPeerConnection`` and its DataChannels (``input``/``auth``/
    ``ping``/``control``) are built by :meth:`_setup_peer_connection`,
    called from :meth:`start` right after the signaling connection is
    established (project plan, stage 7.0) - not eagerly in ``__init__`` as
    before, because building the peer connection needs the ICE server
    list the signaling server sends with its REGISTER ack (see
    app/webrtc/ice_config.py), which isn't known until that connection
    exists. ``input_channel`` is ``None`` until then; this is safe because
    no caller (``ReconnectingController``, ``ConnectScreen``,
    ``MainWindow``) ever reads it before ``on_track`` fires, which can
    only happen after :meth:`start` has run. ``input_channel.enabled``
    stays False until E2EE verification passes, so nothing is actually
    sent even once it exists.

    Security model: see HostSession's docstring (app/webrtc/host_session.py)
    for the full picture. On this side, the incoming video track is held
    back from ``on_track`` (and the auth channel drives ``allow_control``-
    adjacent flows) until :meth:`_run_auth` confirms the host proved it
    knows the same password - only then does the caller ever see real video.

    ``get_rtt()`` (stage 6A, project plan) measures round-trip time over a
    dedicated "ping" DataChannel that the host echoes back verbatim -
    *not* ``pc.getStats()``, despite that being the original plan. The
    installed aiortc version (1.14) has no browser-style candidate-pair
    stats object at all (no ``currentRoundTripTime``); the one RTT-bearing
    stats object it does produce, ``RTCRemoteInboundRtpStreamStats``, is
    only populated on the RTP *sender* side (see aiortc's rtcrtpsender.py) -
    since this is a recvonly connection, ``pc.getStats()`` has no RTT number
    to offer on this side under any circumstance. The echo channel sidesteps
    that gap entirely instead of trying to work around a stat that doesn't
    exist here.

    ``host_ended_session``/``on_session_ended`` (stage 6A bugfix) reflect a
    ``SessionEndMessage`` received over the "control" channel - set when the
    host calls ``HostSession.stop_session()`` deliberately, so callers
    (``ReconnectingController``) can tell that apart from a real drop and
    skip reconnecting, and the GUI can close its viewer window cleanly
    instead of leaving it frozen on the last frame forever (see
    ``app/gui/main_window.py``'s ``_open_viewer``).
    """

    def __init__(
        self,
        server: str,
        device_id: str,
        target_id: str,
        password: str,
        public_key_fingerprint: str | None = None,
    ) -> None:
        self.server = server
        self.device_id = device_id
        self.target_id = target_id
        self._password = password
        self._public_key_fingerprint = public_key_fingerprint

        self.on_status_change: StatusCallback | None = None
        self.on_track: Callable[[MediaStreamTrack], None] | None = None
        self.on_session_ended: Callable[[], None] | None = None

        self._signaling: SignalingClient | None = None
        # Built by _setup_peer_connection(), called from start() once the
        # signaling server's ICE config is known (project plan, stage
        # 7.0) - see the class docstring for why this moved out of
        # __init__.
        self._pc: RTCPeerConnection | None = None
        self.input_channel: InputChannel | None = None
        self._auth_channel: RTCDataChannel | None = None
        self._ping_channel: RTCDataChannel | None = None
        self._control_channel: RTCDataChannel | None = None
        self._pending_ping: asyncio.Future[str] | None = None
        self._verified = False
        self._pending_track: MediaStreamTrack | None = None
        self.host_ended_session = False

    def _setup_peer_connection(self, ice_configuration: RTCConfiguration) -> None:
        pc = RTCPeerConnection(configuration=ice_configuration)
        self._pc = pc

        data_channel = pc.createDataChannel("input")
        self.input_channel = InputChannel(data_channel)
        auth_channel = pc.createDataChannel("auth")
        self._auth_channel = auth_channel
        ping_channel = pc.createDataChannel("ping")
        self._ping_channel = ping_channel
        control_channel = pc.createDataChannel("control")
        self._control_channel = control_channel

        @ping_channel.on("message")
        def on_pong(message: str | bytes) -> None:
            if isinstance(message, bytes):
                return
            if self._pending_ping is not None and not self._pending_ping.done():
                self._pending_ping.set_result(message)

        @control_channel.on("message")
        def on_control_message(message: str | bytes) -> None:
            if isinstance(message, bytes):
                return
            try:
                SessionEndMessage.model_validate_json(message)
            except ValidationError:
                logger.warning("Invalid control message received, ignoring.")
                return
            logger.info("Host ended the session deliberately.")
            self.host_ended_session = True
            self._set_status("failed", "Хост завершил сессию.")
            if self.on_session_ended is not None:
                self.on_session_ended()

        @pc.on("connectionstatechange")
        async def on_connectionstatechange() -> None:
            logger.info("Connection state: %s", pc.connectionState)
            if pc.connectionState == "failed":
                self._set_status("failed", "Соединение не удалось установить.")

        @pc.on("iceconnectionstatechange")
        async def on_iceconnectionstatechange() -> None:
            logger.info("ICE connection state: %s", pc.iceConnectionState)

        @pc.on("track")
        def on_track(track: MediaStreamTrack) -> None:
            logger.info("Track received: %s", track.kind)
            if track.kind == "video":
                # Held back until E2EE verification passes (see
                # _run_auth) - a host that hasn't proven it knows the
                # password isn't trusted with a viewer window yet.
                self._pending_track = track

        @auth_channel.on("open")
        def on_auth_open() -> None:
            asyncio.ensure_future(self._run_auth())

    def _set_status(self, status: str, message: str) -> None:
        if self.on_status_change is not None:
            self.on_status_change(status, message)

    async def _run_auth(self) -> None:
        # Only ever scheduled from the "auth" channel's "open" handler,
        # wired up in _setup_peer_connection() - pc/auth_channel always
        # exist by the time this runs.
        assert self._pc is not None
        assert self._auth_channel is not None
        assert self._pc.localDescription is not None
        assert self._pc.remoteDescription is not None
        fp_host = extract_fingerprint(self._pc.remoteDescription.sdp)
        fp_controller = extract_fingerprint(self._pc.localDescription.sdp)
        if fp_host is None or fp_controller is None:
            self._set_status("failed", "Не удалось проверить сертификат соединения.")
            await self._pc.close()
            return

        self._set_status("verifying", "Проверка ключей...")

        received: asyncio.Future[str] = asyncio.get_event_loop().create_future()

        @self._auth_channel.on("message")
        def on_message(message: str | bytes) -> None:
            if isinstance(message, bytes):
                return
            if not received.done():
                received.set_result(message)

        own_hmac = build_auth_message("controller", self._password, fp_host, fp_controller)
        try:
            self._auth_channel.send(AuthMessage(hmac=own_hmac).model_dump_json())
        except InvalidStateError:
            self._set_status("failed", "Соединение закрылось во время проверки ключей.")
            return

        try:
            raw = await asyncio.wait_for(received, timeout=_AUTH_TIMEOUT)
            peer_hmac = AuthMessage.model_validate_json(raw).hmac
        except (TimeoutError, ValidationError):
            self._set_status("failed", "Неверный пароль или соединение скомпрометировано.")
            await self._pc.close()
            return

        if not verify_auth_message("host", peer_hmac, self._password, fp_host, fp_controller):
            self._set_status("failed", "Неверный пароль или соединение скомпрометировано.")
            await self._pc.close()
            return

        logger.info("E2EE verification succeeded.")
        self._verified = True
        assert self.input_channel is not None
        self.input_channel.enabled = True
        self._set_status("connected", "Подключено")
        if self._pending_track is not None and self.on_track is not None:
            self.on_track(self._pending_track)

    async def get_rtt(self) -> float | None:
        """Round-trip time to the host, in seconds, or None if unmeasurable
        right now (channel not open yet, or the echo didn't come back
        within ``_PING_TIMEOUT`` - e.g. a badly congested link)."""
        # Only called by ViewerWindow, built after on_track fires - the
        # peer connection always exists by then.
        assert self._ping_channel is not None
        if self._ping_channel.readyState != "open":
            return None
        nonce = str(time.monotonic())
        self._pending_ping = asyncio.get_event_loop().create_future()
        sent_at = time.monotonic()
        try:
            self._ping_channel.send(nonce)
        except InvalidStateError:
            self._pending_ping = None
            return None
        try:
            await asyncio.wait_for(self._pending_ping, timeout=_PING_TIMEOUT)
        except TimeoutError:
            return None
        finally:
            self._pending_ping = None
        return time.monotonic() - sent_at

    def _on_signaling_disconnect(self) -> None:
        if self._verified:
            # The P2P session doesn't depend on the signaling connection
            # once established - nothing for the caller to react to.
            logger.info("Signaling connection closed (P2P session already established).")
        else:
            self._set_status("failed", "Связь с сигнальным сервером потеряна.")

    async def start(self) -> None:
        """Register with the signaling server and call the host.

        Bugfix (project plan, stage 7.1): a double-click on "Подключиться"
        (or "Назад" clicked mid-connect - see app/gui/connect_screen.py)
        used to call ``stop()`` on this exact instance while this coroutine
        was still awaiting ``connect()`` below. ``stop()`` sets
        ``self._signaling`` to ``None`` - by the time this coroutine woke
        back up (``connect()`` itself completing successfully regardless,
        since a concurrent ``SignalingClient.close()`` racing early enough
        is a no-op - see its own body), the next line used to read
        ``self._signaling.ice_servers_payload`` and crash with
        ``AttributeError: 'NoneType' object has no attribute
        'ice_servers_payload'``. ``signaling`` (the local variable) stays a
        valid reference throughout regardless of what happens to
        ``self._signaling`` - the ``self._signaling is not signaling``
        checks below are what detect "we were stopped/replaced concurrently"
        and bail out quietly instead of touching now-stale state.
        """
        signaling = SignalingClient(self.server, self.device_id, self._public_key_fingerprint)
        self._signaling = signaling
        signaling.on_disconnect = self._on_signaling_disconnect
        try:
            await signaling.connect()
        except (OSError, websockets.ConnectionClosed):
            # A concurrent stop() can close this exact signaling connection
            # while connect() is still in flight (e.g. once it has a real
            # socket/is waiting on the REGISTER ack) - only swallow this if
            # that's really what happened; a genuine network failure while
            # nobody asked to stop should still be visible.
            if self._signaling is not signaling:
                return
            raise
        except RegistrationRejected as exc:
            # Project plan, stage 8А: this device_id is already live under
            # a different key - impossible before stable per-device IDs.
            if self._signaling is not signaling:
                return
            self._set_status("failed", exc.message)
            return
        if self._signaling is not signaling:
            return

        self._setup_peer_connection(build_rtc_configuration(signaling.ice_servers_payload))
        assert self._pc is not None
        pc = self._pc

        async def on_answer(message: SignalingMessage) -> None:
            payload = SDPPayload.model_validate(message.payload)
            await pc.setRemoteDescription(RTCSessionDescription(sdp=payload.sdp, type=payload.type))
            logger.info("Answer applied, connection is being established.")

        async def on_peer_unavailable(_message: SignalingMessage) -> None:
            logger.error("Host %s is not reachable via the signaling server.", self.target_id)
            self._set_status("failed", "Устройство с таким ID не в сети.")

        async def on_connect_pending(_message: SignalingMessage) -> None:
            self._set_status("pending", "Ждём подтверждения на хосте...")

        async def on_connect_declined(message: SignalingMessage) -> None:
            payload = ConnectDeclinedPayload.model_validate(message.payload)
            self._set_status(
                "failed", _DECLINE_MESSAGES.get(payload.reason, "Подключение отклонено.")
            )

        async def on_error(message: SignalingMessage) -> None:
            # Without this, an ERROR from the server (e.g. the rate limiter
            # in signaling-server/app/rate_limiter.py rejecting an OFFER)
            # went completely unhandled - SignalingClient just logs "no
            # handler registered" at debug level and the caller is left
            # stuck on "Ждём ответа от хоста..." forever.
            payload = ErrorPayload.model_validate(message.payload)
            self._set_status("failed", payload.message)

        signaling.on(MessageType.ANSWER, on_answer)
        signaling.on(MessageType.PEER_UNAVAILABLE, on_peer_unavailable)
        signaling.on(MessageType.CONNECT_PENDING, on_connect_pending)
        signaling.on(MessageType.CONNECT_DECLINED, on_connect_declined)
        signaling.on(MessageType.ERROR, on_error)

        # The controller only receives video, it doesn't send any track -
        # without an explicit recvonly transceiver, createOffer() would
        # produce an SDP with no media section at all, and ICE gathering
        # would never start.
        pc.addTransceiver("video", direction="recvonly")

        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)

        # TODO(mvp): waiting for full ICE gathering instead of trickling
        # candidates - see IceCandidatePayload's docstring in
        # shared/protocol.py for why (aiortc doesn't emit per-candidate
        # events during gathering).
        while pc.iceGatheringState != "complete":
            await asyncio.sleep(0.1)

        if self._signaling is not signaling:
            return

        assert pc.localDescription is not None
        self._set_status("connecting", "Ждём ответа от хоста...")
        await signaling.send_offer(self.target_id, pc.localDescription.sdp)
        logger.info("Offer sent to %s, waiting for an answer ...", self.target_id)

    async def stop(self) -> None:
        # start() may not have reached _setup_peer_connection() yet if
        # stop()/close() races a concurrent connection attempt still
        # awaiting the signaling handshake (project plan, stage 7.0 -
        # before this, self._pc always existed since __init__ built it
        # synchronously) - closing signaling alone is enough in that case.
        if self._pc is not None:
            await self._pc.close()
        if self._signaling is not None:
            await self._signaling.close()
            self._signaling = None
