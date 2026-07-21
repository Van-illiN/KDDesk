"""Reusable host-side WebRTC session.

Registers on the signaling server, accepts incoming offers, shares the
screen, and (if allowed) accepts remote control input. This is the same
logic that used to be inline in app/host.py - it now lives here so both the
console entry point (app/host.py) and the GUI (app/gui/host_screen.py) can
use it without duplicating the connection/negotiation code.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Literal

from aiortc import (
    InvalidStateError,
    RTCConfiguration,
    RTCDataChannel,
    RTCPeerConnection,
    RTCSessionDescription,
)
from protocol import (
    AuthMessage,
    ErrorPayload,
    InputEvent,
    MessageType,
    SDPPayload,
    SessionEndMessage,
    SignalingMessage,
)
from pydantic import ValidationError

from app.input.base import InputInjector
from app.input.factory import create_input_injector
from app.webrtc.ice_config import build_rtc_configuration
from app.webrtc.signaling import RegistrationRejected, SignalingClient
from app.webrtc.track import ScreenShareTrack
from app.webrtc.verification import build_auth_message, extract_fingerprint, verify_auth_message

logger = logging.getLogger(__name__)

_CONFIRMATION_TIMEOUT = 30.0
_AUTH_TIMEOUT = 10.0
_SIGNALING_RECONNECT_INITIAL_DELAY = 2.0
_SIGNALING_RECONNECT_MAX_DELAY = 30.0

_DeclineReason = Literal["declined", "timeout", "busy"]

# Status values passed to HostSession.on_status_change(status, detail):
#   "waiting"        - registered with the server, no active controller
#   "pending"        - an incoming offer is waiting on the confirmation popup
#                      (detail = the requesting controller's device_id)
#   "connected"      - a controller is connected and E2EE-verified (detail = its device_id)
#   "signaling_lost" - the signaling WebSocket dropped and we're
#                      reconnecting (stage 6A); only fired while there's no
#                      active P2P session - see _on_signaling_disconnect.
#   "failed"         - registration was permanently refused (stage 8А -
#                      RegistrationRejected, e.g. this device_id is already
#                      live under a different key); detail is a
#                      human-readable message. Terminal: nothing here
#                      retries automatically, since retrying with the same
#                      (stable, per stage 8А) identity would fail the same
#                      way until whatever's holding the ID disconnects.
StatusCallback = Callable[[str, str | None], None]

# Called with the requesting controller's device_id when
# require_confirmation is on; must resolve to True (allow) or False (deny).
# See app/gui/confirm_dialog.py for the GUI's non-blocking implementation.
ConfirmCallback = Callable[[str], Awaitable[bool]]


def _dispatch_input_event(event: InputEvent, injector: InputInjector) -> None:
    if event.type == "mouse_move":
        if event.x is not None and event.y is not None:
            injector.move_mouse(event.x, event.y)
    elif event.type == "mouse_down":
        if event.button is not None:
            injector.mouse_down(event.button)
    elif event.type == "mouse_up":
        if event.button is not None:
            injector.mouse_up(event.button)
    elif event.type == "key_down":
        # scan_code (positional, from the controller's low-level keyboard
        # hook - see shared/protocol.py's InputEvent docstring, project plan
        # stage 7К) takes priority over the older name-based key when both
        # could theoretically be present - it's the more precise form.
        if event.scan_code is not None:
            injector.key_down_scan(event.scan_code, event.extended or False, event.virtual_key)
        elif event.key is not None:
            injector.key_down(event.key)
    elif event.type == "key_up":
        if event.scan_code is not None:
            injector.key_up_scan(event.scan_code, event.extended or False, event.virtual_key)
        elif event.key is not None:
            injector.key_up(event.key)
    elif event.type == "scroll" and event.scroll_dy is not None:
        injector.scroll(event.scroll_dy)


class HostSession:
    """Owns one host's signaling registration and (at most one) active
    WebRTC connection with a controller.

    ``allow_control``/``require_confirmation`` are plain public attributes
    rather than constructor arguments set once - the GUI's checkboxes
    toggle them live, mid-session, same as before stage 5.

    Security model (project plan, stage 5): ``password`` is never sent over
    the network in any form, plain or hashed - it only seeds an HMAC each
    side computes locally over the DTLS certificate fingerprints it
    observes in the SDP (see app/webrtc/verification.py). Until that
    handshake succeeds over the "auth" DataChannel, this session sends
    black frames instead of the real screen (``ScreenShareTrack.verified``)
    and ignores every input event, so a wrong password - or a signaling
    server tampering with the SDP in transit - can't leak or control
    anything real even for the brief moment negotiation takes.

    # TODO(config): the password lives only in this process's memory for
    # the session's lifetime and is never persisted - if a config file is
    # ever added (see app/gui/start_screen.py's docstring for why there
    # isn't one yet), a saved password must be stored as an argon2/bcrypt
    # hash, never plaintext. There's nothing to hash today because there's
    # nothing written to disk today.
    """

    def __init__(
        self,
        server: str,
        device_id: str,
        password: str,
        public_key_fingerprint: str | None = None,
    ) -> None:
        self.server = server
        self.device_id = device_id
        self._password = password
        self._public_key_fingerprint = public_key_fingerprint
        self.allow_control = False
        self.require_confirmation = True

        self.on_status_change: StatusCallback | None = None
        self.on_connect_request: ConfirmCallback | None = None

        self._signaling: SignalingClient | None = None
        # Overwritten in start()/_reconnect_signaling() once the signaling
        # server's REGISTER ack is known - this default (project plan,
        # stage 7.0) only applies for the brief window before that, and
        # matches today's behavior if the server never sends ICE config at
        # all (see app/webrtc/ice_config.py).
        self._ice_configuration: RTCConfiguration = build_rtc_configuration(None)
        self._pc: RTCPeerConnection | None = None
        self._track: ScreenShareTrack | None = None
        self._injector: InputInjector | None = None
        self._warned_no_control = False
        self._verified = False
        self._reconnecting = False
        self._reconnect_task: asyncio.Task[None] | None = None
        self._control_channel: RTCDataChannel | None = None

    def _set_status(self, status: str, detail: str | None) -> None:
        if self.on_status_change is not None:
            self.on_status_change(status, detail)

    async def start(self) -> None:
        """Connect to the signaling server and start waiting for offers."""
        self._signaling = SignalingClient(self.server, self.device_id, self._public_key_fingerprint)
        self._signaling.on_disconnect = self._on_signaling_disconnect
        try:
            await self._signaling.connect()
        except RegistrationRejected as exc:
            # Project plan, stage 8А: the signaling server now refuses to
            # hand out a device_id that's already live under a different
            # device's key - impossible before this stage (device IDs used
            # to be single-use random strings), a real scenario now that
            # they're stable per device (see client/app/identity.py).
            self._signaling = None
            self._set_status("failed", exc.message)
            return
        self._ice_configuration = build_rtc_configuration(self._signaling.ice_servers_payload)
        self._signaling.on(MessageType.OFFER, self._on_offer)
        self._signaling.on(MessageType.ERROR, self._on_error)
        self._set_status("waiting", None)

    async def _on_error(self, message: SignalingMessage) -> None:
        # Minimum reaction requested (project plan, stage 6A bugfix): don't
        # crash, just make the failure visible - e.g. the rate limiter in
        # signaling-server/app/rate_limiter.py rejecting an OFFER from some
        # controller shows up here.
        payload = ErrorPayload.model_validate(message.payload)
        logger.warning("Signaling server reported an error: %s", payload.message)

    def _on_signaling_disconnect(self) -> None:
        if self._reconnecting:
            return
        self._reconnecting = True
        if self._pc is None:
            self._set_status("signaling_lost", None)
        else:
            # An active P2P session doesn't depend on the signaling
            # WebSocket at all once negotiated - don't alarm the user with a
            # status change for something that isn't affecting their video.
            logger.warning(
                "Signaling connection lost while a controller is connected - "
                "the active session is unaffected; reconnecting to the "
                "signaling server in the background."
            )
        self._reconnect_task = asyncio.ensure_future(self._reconnect_signaling())

    async def _reconnect_signaling(self) -> None:
        delay = _SIGNALING_RECONNECT_INITIAL_DELAY
        while True:
            await asyncio.sleep(delay)
            signaling = SignalingClient(self.server, self.device_id, self._public_key_fingerprint)
            signaling.on_disconnect = self._on_signaling_disconnect
            try:
                await signaling.connect()
            except OSError:
                # Server still unreachable - keep trying, no attempt limit
                # (project plan, stage 6A) but cap the delay so we don't end
                # up waiting minutes between tries.
                # TODO(mvp): a permanently wrong --server URL loops forever
                # here too - disambiguating "misconfigured" from "server
                # temporarily down" is out of scope for this MVP policy.
                delay = min(delay * 2, _SIGNALING_RECONNECT_MAX_DELAY)
                continue
            except RegistrationRejected as exc:
                # Project plan, stage 8А: someone else grabbed this
                # device_id while we were briefly disconnected - retrying
                # won't fix that on its own, so stop looping and surface it
                # instead (see start()'s own handling of the same exception).
                self._reconnecting = False
                self._set_status("failed", exc.message)
                return

            self._signaling = signaling
            self._ice_configuration = build_rtc_configuration(signaling.ice_servers_payload)
            self._signaling.on(MessageType.OFFER, self._on_offer)
            self._reconnecting = False
            logger.info("Reconnected to the signaling server.")
            if self._pc is None:
                self._set_status("waiting", None)
            # else: an active P2P session's status was never changed above,
            # so there's nothing to restore.
            return

    async def _decline(self, controller_id: str, reason: _DeclineReason) -> None:
        assert self._signaling is not None
        await self._signaling.send_connect_declined(controller_id, reason)

    async def _on_offer(self, message: SignalingMessage) -> None:
        controller_id = message.sender_id

        if self._pc is not None:
            # TODO(mvp): single active session only - proper reconnect /
            # multi-session support is future work (see project plan, stage 7).
            logger.warning(
                "Already have an active connection, declining new offer from %s", controller_id
            )
            await self._decline(controller_id, "busy")
            return

        if self.require_confirmation:
            assert self._signaling is not None
            await self._signaling.send_connect_pending(controller_id)
            self._set_status("pending", controller_id)

            allowed = False
            reason: _DeclineReason = "declined"
            if self.on_connect_request is not None:
                try:
                    allowed = await asyncio.wait_for(
                        self.on_connect_request(controller_id), timeout=_CONFIRMATION_TIMEOUT
                    )
                except TimeoutError:
                    allowed = False
                    reason = "timeout"
            # else: no UI attached to answer the popup - shouldn't happen
            # for the GUI (it always sets on_connect_request); fail safe by
            # declining rather than silently auto-approving.

            if not allowed:
                logger.info("Connection from %s declined (%s)", controller_id, reason)
                await self._decline(controller_id, reason)
                self._set_status("waiting", None)
                return

        logger.info("Offer accepted from %s", controller_id)
        pc = RTCPeerConnection(configuration=self._ice_configuration)
        self._pc = pc
        self._verified = False

        @pc.on("connectionstatechange")
        async def on_connectionstatechange() -> None:
            logger.info("Connection state: %s", pc.connectionState)
            # Guard against a stale event: pyee schedules async handlers as
            # background tasks rather than awaiting them inline (see
            # pc.close() below), so this can fire *after* a newer pc has
            # already replaced this one (e.g. stop_session() followed
            # quickly by a new offer). Tearing down unconditionally would
            # wipe out the new, unrelated connection's state.
            if pc.connectionState in ("closed", "failed", "disconnected") and self._pc is pc:
                await self._teardown_connection()

        @pc.on("iceconnectionstatechange")
        async def on_iceconnectionstatechange() -> None:
            logger.info("ICE connection state: %s", pc.iceConnectionState)

        @pc.on("datachannel")
        def on_datachannel(channel: RTCDataChannel) -> None:
            logger.info("Data channel received: %s", channel.label)
            if channel.label == "auth":
                self._wire_auth_channel(channel, pc, controller_id)
            elif channel.label == "input":
                self._wire_input_channel(channel)
            elif channel.label == "ping":
                self._wire_ping_channel(channel)
            elif channel.label == "control":
                self._control_channel = channel

        track = ScreenShareTrack()
        self._track = track
        pc.addTrack(track)

        payload = SDPPayload.model_validate(message.payload)
        await pc.setRemoteDescription(RTCSessionDescription(sdp=payload.sdp, type=payload.type))

        answer = await pc.createAnswer()
        await pc.setLocalDescription(answer)

        # TODO(mvp): waiting for full ICE gathering instead of trickling
        # candidates - see IceCandidatePayload's docstring in
        # shared/protocol.py for why (aiortc doesn't emit per-candidate
        # events during gathering).
        while pc.iceGatheringState != "complete":
            await asyncio.sleep(0.1)

        assert pc.localDescription is not None
        assert self._signaling is not None
        await self._signaling.send_answer(controller_id, pc.localDescription.sdp)
        logger.info("Answer sent to %s", controller_id)

    def _wire_input_channel(self, channel: RTCDataChannel) -> None:
        @channel.on("message")
        def on_message(message: str | bytes) -> None:
            if isinstance(message, bytes):
                return  # TODO(mvp): only JSON text messages are supported
            if not self._verified:
                # Ignore all control input until E2EE verification passes -
                # see the class docstring's security model.
                return
            try:
                event = InputEvent.model_validate_json(message)
            except ValidationError:
                logger.warning("Invalid input event received, ignoring.")
                return

            if not self.allow_control:
                if not self._warned_no_control:
                    logger.warning(
                        "Control input received but remote control is not allowed, ignoring."
                    )
                    self._warned_no_control = True
                else:
                    logger.debug("Ignoring input event (control not allowed).")
                return

            if self._injector is None:
                self._injector = create_input_injector()
            _dispatch_input_event(event, self._injector)

    def _wire_ping_channel(self, channel: RTCDataChannel) -> None:
        """Echo every message back verbatim - ControllerSession.get_rtt()
        times this round trip. Gated on ``_verified`` like everything else
        here (see the class docstring's security model), even though an
        opaque timestamp echo leaks nothing on its own - consistency with
        the "nothing works before verification" rule is simpler to reason
        about than carving out an exception for this one channel.
        """

        @channel.on("message")
        def on_message(message: str | bytes) -> None:
            if isinstance(message, bytes) or not self._verified:
                return
            with contextlib.suppress(InvalidStateError):
                channel.send(message)

    def _wire_auth_channel(
        self, channel: RTCDataChannel, pc: RTCPeerConnection, controller_id: str
    ) -> None:
        def start_auth() -> None:
            asyncio.ensure_future(self._run_auth(channel, pc, controller_id))

        # aiortc's RTCSctpTransport marks a received channel "open" (firing
        # its "open" event) *before* emitting "datachannel" to the app (see
        # rtcsctptransport.py) - by the time we get here and attach an
        # "open" listener, that event has always already fired and been
        # missed. Checking readyState directly handles that deterministically,
        # instead of waiting forever for an event that will never come.
        if channel.readyState == "open":
            start_auth()
        else:
            channel.on("open", start_auth)

    async def _run_auth(
        self, channel: RTCDataChannel, pc: RTCPeerConnection, controller_id: str
    ) -> None:
        assert pc.localDescription is not None
        assert pc.remoteDescription is not None
        fp_host = extract_fingerprint(pc.localDescription.sdp)
        fp_controller = extract_fingerprint(pc.remoteDescription.sdp)
        if fp_host is None or fp_controller is None:
            logger.warning("No DTLS fingerprint found in SDP, refusing connection.")
            await pc.close()
            return

        received: asyncio.Future[str] = asyncio.get_event_loop().create_future()

        @channel.on("message")
        def on_message(message: str | bytes) -> None:
            if isinstance(message, bytes):
                return
            if not received.done():
                received.set_result(message)

        own_hmac = build_auth_message("host", self._password, fp_host, fp_controller)
        try:
            channel.send(AuthMessage(hmac=own_hmac).model_dump_json())
        except InvalidStateError:
            logger.debug("Auth channel closed before the handshake could start.")
            return

        try:
            raw = await asyncio.wait_for(received, timeout=_AUTH_TIMEOUT)
            peer_hmac = AuthMessage.model_validate_json(raw).hmac
        except (TimeoutError, ValidationError):
            logger.warning("E2EE verification with %s timed out or was malformed.", controller_id)
            await pc.close()
            return

        if not verify_auth_message("controller", peer_hmac, self._password, fp_host, fp_controller):
            logger.warning(
                "E2EE verification with %s failed (wrong password or tampered connection).",
                controller_id,
            )
            await pc.close()
            return

        logger.info("E2EE verification with %s succeeded.", controller_id)
        self._verified = True
        if self._track is not None:
            self._track.verified = True
        self._set_status("connected", controller_id)

    async def _teardown_connection(self) -> None:
        if self._track is not None:
            # pc.close() does not stop the tracks it was given, so the
            # screen capture backend (and any thread it owns, e.g. dxcam's)
            # must be stopped explicitly or the process would hang on exit.
            self._track.stop()
            self._track = None
        self._pc = None
        self._control_channel = None
        self._injector = None
        self._warned_no_control = False
        self._verified = False
        self._set_status("waiting", None)

    async def stop_session(self) -> None:
        """Close the current connection (if any) but keep listening for new offers.

        Tells the controller this was deliberate, over the already-open
        "control" DataChannel, *before* closing the pc (closing it would
        take the channel down first) - see SessionEndMessage's docstring
        (shared/protocol.py) for why this doesn't go through the signaling
        server instead. Best-effort: if the channel never opened (e.g.
        stopped mid-handshake) there's nothing to tell the controller and
        it'll just see the connection drop, same as before this fix.
        """
        if self._control_channel is not None and self._control_channel.readyState == "open":
            with contextlib.suppress(InvalidStateError):
                self._control_channel.send(SessionEndMessage(reason="stopped").model_dump_json())
        if self._pc is not None:
            await self._pc.close()
        await self._teardown_connection()

    async def shutdown(self) -> None:
        """Fully stop: close any active connection and leave the signaling server."""
        await self.stop_session()
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reconnect_task
            self._reconnect_task = None
        if self._signaling is not None:
            await self._signaling.close()
            self._signaling = None
