"""Reusable controller-side WebRTC session.

Connects to the signaling server and calls a host by device_id, exposing
the incoming video track and the outgoing input DataChannel. This is the
same logic that used to be inline in app/controller.py - it now lives here
so both the console entry point (app/controller.py) and the GUI
(app/gui/connect_screen.py) can use it without duplicating the connection/
negotiation code.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable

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
    TrustMessage,
)
from pydantic import ValidationError

from app.identity import DeviceIdentity
from app.webrtc.channel_trace import trace_channel
from app.webrtc.ice_config import build_rtc_configuration
from app.webrtc.input_channel import InputChannel
from app.webrtc.signaling import Handler, RegistrationRejected
from app.webrtc.signaling_hub import SignalingHub, SignalingSubscription
from app.webrtc.verification import (
    build_auth_message,
    derive_session_key,
    extract_fingerprint,
    trust_signed_bytes,
    verify_auth_message,
)

logger = logging.getLogger(__name__)

_AUTH_TIMEOUT = 10.0
_TRUST_TIMEOUT = 10.0
_PING_TIMEOUT = 2.0

# Project plan, stage 9З: how long to wait after "Offer sent" before telling
# the user something instead of nothing. Before this, that log line was simply
# where the story ended - the GUI sat on "Ждём ответа от хоста..." forever.
#
# 15 s: a host that is going to answer does so in about 5 (accept -> answer in
# the logs), so this is triple the observed time and still short enough that a
# wrong ID doesn't feel like a hang.
_ANSWER_TIMEOUT = 15.0
# ... unless the host told us it's showing its confirmation prompt, in which
# case a *human* is now in the loop and 15 s is nothing. The host's own
# _CONFIRMATION_TIMEOUT is 30 s, after which it auto-declines and tells us, so
# this only has to outlast that plus travel time: waiting 45 s guarantees we
# hear the host's real verdict instead of timing out just before it arrives.
_ANSWER_TIMEOUT_PENDING = 45.0
# From a valid answer to a working connection. Matches the host's own
# _CONNECT_TIMEOUT so both sides give up on a stalled ICE negotiation at
# roughly the same moment rather than one waiting on the other.
_ICE_TIMEOUT = 20.0

_DECLINE_MESSAGES = {
    "declined": "Хост отклонил подключение.",
    "timeout": "Хост не подтвердил подключение вовремя.",
    "busy": "Хост уже занят другим подключением.",
    "not_accepting": "Хост сейчас не принимает новые подключения.",
}

# Status values passed to ControllerSession.on_status_change(status, message):
#   "connecting" - offer sent, waiting for the host's answer
#   "pending"    - host is showing its confirmation popup
#   "verifying"  - WebRTC connected, checking the password-derived E2EE handshake
#   "connected"  - verification passed, video track handed to on_track
#   "cancelled"  - the user dismissed the password prompt (project plan,
#                  stage 8Е) - not an error, a deliberate choice; the pc is
#                  already closed by the time this fires
#   "failed"     - could not connect, or was declined/timed out/rejected
#                  (message explains why, human-readable, deliberately vague
#                  about *which* side of the password check failed)
StatusCallback = Callable[[str, str], None]

# Called when the host asks for a password over the "auth" channel (project
# plan, stage 8Е) - attempts_remaining is for display only (counts down 3,
# 2, 1), is_retry distinguishes a fresh ask from "the previous guess was
# wrong, try again" so a dialog can show that. Returns the password to try,
# or None to cancel (see the "cancelled" status above).
PasswordCallback = Callable[[int | None, bool], Awaitable[str | None]]


class ControllerSession:
    """Owns one controller-side WebRTC connection attempt to a single host.

    The ``RTCPeerConnection`` and its DataChannels (``input``/``auth``/
    ``trust``/``ping``/``control``) are built by :meth:`_setup_peer_connection`,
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
        identity: DeviceIdentity,
        target_id: str,
        password: str | None = None,
        hub: SignalingHub | None = None,
    ) -> None:
        self.server = server
        self._identity = identity
        self.device_id = identity.device_id
        self.target_id = target_id
        self._password = password
        # Project plan, stage 9З: normally the process-wide hub, shared with
        # the HostSession - hosting and connecting out from the same machine
        # used to open two connections under one device_id and evict each
        # other on the server. A private one is built only when nobody hands
        # one over (app/controller.py, and tests that build a session
        # directly); only then is it this session's to close.
        self.hub = hub if hub is not None else SignalingHub(server, identity)
        self._owns_hub = hub is None

        self.on_status_change: StatusCallback | None = None
        self.on_track: Callable[[MediaStreamTrack], None] | None = None
        self.on_session_ended: Callable[[], None] | None = None
        # Project plan, stage 8Е - see PasswordCallback's docstring.
        self.on_password_required: PasswordCallback | None = None

        self._subscription: SignalingSubscription | None = None
        # Built by _setup_peer_connection(), called from start() once the
        # signaling server's ICE config is known (project plan, stage
        # 7.0) - see the class docstring for why this moved out of
        # __init__.
        self._pc: RTCPeerConnection | None = None
        self.input_channel: InputChannel | None = None
        self._auth_channel: RTCDataChannel | None = None
        self._trust_channel: RTCDataChannel | None = None
        self._ping_channel: RTCDataChannel | None = None
        self._control_channel: RTCDataChannel | None = None
        self._pending_ping: asyncio.Future[str] | None = None
        self._verified = False
        self._pending_track: MediaStreamTrack | None = None
        self.host_ended_session = False
        # Project plan, stage 8Е: set when the host explicitly refused this
        # connection (wrong password, exhausted attempts, or a claimed-trust
        # signature/key check that failed) rather than ending one already in
        # progress - distinct from host_ended_session, which is specifically
        # about a deliberate "Остановить" on an already-established session.
        # ReconnectingController checks this before retrying (see its
        # should_reconnect) - a refusal like these won't change on its own
        # within a few seconds' backoff, so retrying would just loop.
        self.auth_failed = False
        # Cancelled explicitly in stop() (project plan, stage 8Б) - a
        # left-running trust-check task still awaiting a "granted" message
        # that will never come (untrusted/first-ever connection) was found
        # to make the *host's* pc.close() hang indefinitely (empirically
        # confirmed - see the diagnosis in this stage's changelog entry;
        # not fully root-caused inside aiortc's SCTP/DTLS teardown, but
        # cancelling this task before closing reliably avoids it). _auth_task
        # (stage 8Е) needs the same treatment now that it can wait on a
        # human via on_password_required.
        self._trust_task: asyncio.Task[None] | None = None
        self._auth_task: asyncio.Task[None] | None = None
        # Project plan, stage 9З: the single "somebody should have said
        # something by now" task. One slot, not three, because the phases are
        # strictly sequential - waiting for an answer, then waiting for ICE -
        # and re-arming makes the handover explicit. See _arm_answer_watchdog.
        self._watchdog: asyncio.Task[None] | None = None
        self._answer_received = False
        # Set by the CONNECT_PENDING handler: the host is showing its
        # confirmation prompt, so a human is now the slow part. Changes both
        # how long we wait and what we say when we stop waiting.
        self._host_is_asking = False

    def _setup_peer_connection(self, ice_configuration: RTCConfiguration) -> None:
        pc = RTCPeerConnection(configuration=ice_configuration)
        self._pc = pc

        data_channel = pc.createDataChannel("input")
        self.input_channel = InputChannel(data_channel)
        auth_channel = pc.createDataChannel("auth")
        self._auth_channel = auth_channel
        trust_channel = pc.createDataChannel("trust")
        self._trust_channel = trust_channel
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
                parsed = SessionEndMessage.model_validate_json(message)
            except ValidationError:
                logger.warning("Invalid control message received, ignoring.")
                return

            if parsed.reason == "wrong_password":
                logger.info("Host closed the connection: too many wrong password attempts.")
                self.auth_failed = True
                self._set_status("failed", "Превышено количество попыток ввода пароля.")
                return
            if parsed.reason == "trust_failed":
                logger.info("Host closed the connection: trust check failed.")
                self.auth_failed = True
                self._set_status(
                    "failed", "Ключ доверенного устройства изменился - подключение отклонено."
                )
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
            self._auth_task = asyncio.ensure_future(self._run_auth())

        @trust_channel.on("open")
        def on_trust_open() -> None:
            self._trust_task = asyncio.ensure_future(self._run_controller_trust())

    def _set_status(self, status: str, message: str) -> None:
        if self.on_status_change is not None:
            self.on_status_change(status, message)

    async def _close_pc_after_auth_failure(self) -> None:
        """Closes ``self._pc`` the same safe way :meth:`stop` does - cancels
        a still-running ``_trust_task`` first (project plan, stage 8Е).

        A left-running trust-check task was already found once to make
        ``pc.close()`` hang indefinitely (see ``_trust_task``'s own comment
        in ``__init__`` for the original diagnosis, from before this
        method existed) - that fix cancelled it inside :meth:`stop`, but
        every failure branch in :meth:`_run_auth` closed ``self._pc``
        directly instead of going through :meth:`stop` (which cancels
        *and awaits* ``_auth_task`` too - impossible to do to yourself from
        inside your own coroutine). Confirmed by reproducing the exact same
        hang from one of these direct-close branches (a cancelled password
        prompt, with the "trust" channel's own challenge-response still
        in flight) - this helper is the fix, used everywhere in
        :meth:`_run_auth` that used to call ``self._pc.close()`` on its own.
        """
        if self._trust_task is not None and not self._trust_task.done():
            self._trust_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._trust_task
        if self._pc is not None:
            await self._pc.close()

    async def _run_auth(self) -> None:
        """Password-based E2EE verification over the "auth" DataChannel
        (project plan, stage 8Е rewrite - see ``AuthMessage``'s docstring in
        ``shared/protocol.py`` for the full sequence/reasoning). Only ever
        scheduled from the "auth" channel's "open" handler, wired up in
        _setup_peer_connection() - pc/auth_channel always exist by the time
        this runs.

        Sequential, not simultaneous: the host now asks for a password only
        when it needs one, so this waits to be asked first rather than
        sending a guess up front. A trust-candidate host (see
        ``HostSession._is_trust_candidate``) may never send anything on this
        channel at all - entirely normal, the "trust" channel (running
        independently via ``_run_controller_trust``) decides that
        connection's fate instead.
        """
        assert self._pc is not None
        assert self._auth_channel is not None
        assert self._pc.localDescription is not None
        assert self._pc.remoteDescription is not None
        fp_host = extract_fingerprint(self._pc.remoteDescription.sdp)
        fp_controller = extract_fingerprint(self._pc.localDescription.sdp)
        if fp_host is None or fp_controller is None:
            self._set_status("failed", "Не удалось проверить сертификат соединения.")
            await self._close_pc_after_auth_failure()
            return

        received: asyncio.Future[AuthMessage] = asyncio.get_event_loop().create_future()

        @self._auth_channel.on("message")
        def on_message(message: str | bytes) -> None:
            if isinstance(message, bytes):
                trace_channel("<-", "auth", message)
                return
            try:
                parsed = AuthMessage.model_validate_json(message)
            except ValidationError:
                trace_channel("<-", "auth", message)
                return
            trace_channel("<-", "auth", message, parsed.type)
            if not received.done():
                received.set_result(parsed)

        try:
            request = await asyncio.wait_for(received, timeout=_AUTH_TIMEOUT)
        except TimeoutError:
            return

        self._set_status("verifying", "Проверка ключей...")

        # A pre-supplied password (constructor argument - the GUI's
        # password field, or the CLI's --password) is tried once before
        # ever asking on_password_required, saving a round trip through a
        # dialog for a user who already typed the right one. Reset to None
        # after any wrong attempt so every later round asks interactively.
        password = self._password
        is_retry = False

        while True:
            if request.type != "password_required":
                return  # unexpected/malformed - nothing to salvage

            if password is None:
                if self.on_password_required is None:
                    return
                password = await self.on_password_required(request.attempts_remaining, is_retry)
                if password is None:
                    self._set_status("cancelled", "Подключение отменено.")
                    await self._close_pc_after_auth_failure()
                    return

            # Project plan, stage 8Ж: password can change on every loop
            # iteration (reset to None above on a wrong guess, re-prompted
            # via on_password_required), so - unlike the host side, where
            # the password is fixed for the whole call - the derived key
            # must be recomputed per attempt too. Run via to_thread - see
            # verification.py's module docstring for why this must never be
            # awaited directly on the event loop. The same derived_key is
            # reused below for verifying the host's returning proof, since
            # both calls share this iteration's password/fingerprints.
            derived_key = await asyncio.to_thread(
                derive_session_key, password, fp_host, fp_controller
            )

            received = asyncio.get_event_loop().create_future()
            own_hmac = build_auth_message("controller", derived_key, fp_host, fp_controller)
            try:
                outgoing = AuthMessage(type="hmac", hmac=own_hmac).model_dump_json()
                trace_channel("->", "auth", outgoing, "hmac")
                self._auth_channel.send(outgoing)
            except InvalidStateError:
                if self._verified:
                    # The host isn't currently accepting password connections
                    # at all (project plan, stage 8Б followup) - HostSession's
                    # own _run_auth returns immediately without ever touching
                    # this channel when its self.password is None, which can
                    # tear the channel down before this send. That's not a
                    # failure: the session already verified via the trust
                    # route, running independently on the "trust" channel.
                    logger.info(
                        "Auth channel unavailable, but the session is already "
                        "verified via the trust route - ignoring."
                    )
                    return
                self._set_status("failed", "Соединение закрылось во время проверки ключей.")
                return

            try:
                response = await asyncio.wait_for(received, timeout=_AUTH_TIMEOUT)
            except TimeoutError:
                if self._verified:
                    # Same reasoning as above: no response at all is exactly
                    # what a host with no password configured looks like -
                    # not a wrong-password signal - and the trust route
                    # already proved this session out.
                    logger.info(
                        "Host never responded on the auth channel, but the "
                        "session is already verified via the trust route - "
                        "ignoring."
                    )
                    return
                self._set_status("failed", "Хост не ответил вовремя.")
                await self._close_pc_after_auth_failure()
                return

            if response.type == "password_required":
                # Wrong guess - the host is asking again with a decremented
                # attempts_remaining.
                request = response
                password = None
                is_retry = True
                continue

            # Deliberately NOT guarded by self._verified like the branches
            # above: a response that *arrived but didn't match* is a
            # positive signal of a certificate/password mismatch (a spoofed
            # or stale host), not an absence of signal - it must never be
            # suppressed by an unrelated trust-route success.
            if (
                response.type == "hmac"
                and response.hmac is not None
                and verify_auth_message("host", response.hmac, derived_key, fp_host, fp_controller)
            ):
                logger.info("E2EE verification succeeded.")
                self._mark_verified()
                return

            self._set_status("failed", "Неверный пароль или соединение скомпрометировано.")
            await self._close_pc_after_auth_failure()
            return

    def _mark_verified(self) -> None:
        """Shared success path for both the password (``_run_auth``) and
        trusted-signature (``_run_controller_trust``) routes (project plan,
        stage 8Б) - idempotent, since either one can legitimately win the
        race (the host answers whichever finishes first, but both tasks
        keep running independently and could both eventually succeed)."""
        if self._verified:
            return
        self._verified = True
        assert self.input_channel is not None
        self.input_channel.enabled = True
        self._set_status("connected", "Подключено")
        if self._pending_track is not None and self.on_track is not None:
            self.on_track(self._pending_track)

    async def _run_controller_trust(self) -> None:
        """Attempts trusted-signature auth over the "trust" channel
        (project plan, stage 8Б) - always, regardless of whether this
        device actually *is* trusted by the host (it has no way to know in
        advance; that's the host's ``TrustStore``'s call, not this side's).
        Not receiving a challenge, or not receiving "granted" back, are
        both entirely normal outcomes (not-yet-trusted device, or a
        never-before-seen host) - this returns quietly either way and lets
        the password path (``_run_auth``, running concurrently) decide the
        session's actual outcome.
        """
        assert self._pc is not None
        assert self._trust_channel is not None
        assert self._pc.localDescription is not None
        assert self._pc.remoteDescription is not None
        fp_host = extract_fingerprint(self._pc.remoteDescription.sdp)
        fp_controller = extract_fingerprint(self._pc.localDescription.sdp)
        if fp_host is None or fp_controller is None:
            return  # _run_auth() independently fails the same way

        challenge_received: asyncio.Future[str] = asyncio.get_event_loop().create_future()
        granted_received: asyncio.Future[None] = asyncio.get_event_loop().create_future()

        @self._trust_channel.on("message")
        def on_message(message: str | bytes) -> None:
            if isinstance(message, bytes):
                trace_channel("<-", "trust", message)
                return
            try:
                parsed = TrustMessage.model_validate_json(message)
            except ValidationError:
                trace_channel("<-", "trust", message)
                return
            trace_channel("<-", "trust", message, parsed.type)
            if parsed.type == "challenge" and parsed.challenge is not None:
                if not challenge_received.done():
                    challenge_received.set_result(parsed.challenge)
            elif parsed.type == "granted" and not granted_received.done():
                granted_received.set_result(None)

        # All three exits below (including the InvalidStateError further
        # down) log at debug so the log can always say which step of the
        # exchange stopped (project plan, stage 9К). Only the
        # InvalidStateError one is also promoted to a visible "failed" status
        # (stage 9И "blind fix") - both TimeoutErrors here are deliberately
        # left silent: they are the *routine* outcome for the common case of
        # an untrusted device (see this method's docstring), racing against
        # _run_auth's password prompt, which has no timeout of its own while
        # waiting on the user. Surfacing "failed" from either timeout would
        # yank an in-progress password dialog away on any login slower than
        # _TRUST_TIMEOUT - a real regression, not a blind no-op-risk fix.
        # 9И's actual repro (one-sided trust revocation hanging the
        # controller) is not diagnosed or fixed here - it needs its own
        # investigation once reproducible.
        try:
            challenge = await asyncio.wait_for(challenge_received, timeout=_TRUST_TIMEOUT)
        except TimeoutError:
            logger.debug(
                "Trust: no challenge from the host within %.0fs - "
                "leaving the outcome to the password path.",
                _TRUST_TIMEOUT,
            )
            return

        signed = trust_signed_bytes(challenge, fp_host, fp_controller)
        response = TrustMessage(
            type="response",
            public_key=self._identity.public_key_hex(),
            signature=self._identity.sign(signed),
        )
        try:
            outgoing = response.model_dump_json()
            trace_channel("->", "trust", outgoing, "response")
            self._trust_channel.send(outgoing)
        except InvalidStateError:
            # Unlike the two TimeoutError exits below, this one is not a
            # routine outcome of the password path racing ahead (project
            # plan, stage 9И "blind fix") - the channel closing mid-handshake
            # is unambiguously abnormal, so it's safe to surface without
            # risking an in-progress password prompt being yanked away.
            # Reuses the same "failed" status the host-initiated trust_failed
            # control message already reports through (see
            # on_control_message above) rather than inventing a new one.
            logger.debug("Trust: channel closed before the signed response could be sent.")
            self._set_status("failed", "Доверие не подтверждено - подключитесь заново.")
            return

        try:
            await asyncio.wait_for(granted_received, timeout=_TRUST_TIMEOUT)
        except TimeoutError:
            logger.debug(
                "Trust: response sent but no 'granted' within %.0fs - "
                "the host does not (or no longer) trusts this device.",
                _TRUST_TIMEOUT,
            )
            return

        logger.info("Trusted-device verification succeeded.")
        self._mark_verified()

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

    def _on_signaling_lost(self) -> None:
        """The hub lost its connection and is reconnecting.

        A verified session doesn't care - it stopped depending on signaling
        the moment the P2P connection came up.

        An *unverified* attempt is over, though, and the right move is to say
        so immediately rather than let _ANSWER_TIMEOUT run out (project plan,
        stage 9З). The offer went out on a socket the server has since
        dropped; the host is answering into it, and that answer cannot arrive
        on the replacement connection. Waiting the full 15 s would buy nothing
        and would end with "Хост не отвечает" - blaming a host that answered
        perfectly well. The message says what actually happened, and says to
        try again, because ReconnectingController deliberately doesn't retry a
        first attempt on its own (see its class docstring).
        """
        if self._verified:
            logger.info("Signaling connection closed (P2P session already established).")
            return
        logger.warning("Signaling connection lost before the answer arrived - abandoning attempt.")
        self._cancel_watchdog()
        # Released here and not left to stop(): this attempt is over, and a
        # subscription outliving it would keep the hub reconnecting on its
        # behalf - re-registering the device_id just to hold it, and evicting
        # whichever connection legitimately has it by then. See
        # SignalingHub._on_disconnect for the other half of this.
        subscription = self._subscription
        self._subscription = None
        if subscription is not None:
            self.hub.unsubscribe(subscription)
        self._set_status(
            "failed", "Связь с сервером прервалась во время подключения. Попробуй ещё раз."
        )

    def _on_registration_rejected(self, message: str) -> None:
        # Project plan, stage 8А: this device_id is live under a different
        # key. Terminal for the whole process - the hub has stopped retrying.
        self._cancel_watchdog()
        self._set_status("failed", message)

    def _cancel_watchdog(self) -> None:
        if self._watchdog is not None and not self._watchdog.done():
            self._watchdog.cancel()
        self._watchdog = None

    def _arm_answer_watchdog(self, timeout: float) -> None:
        """(Re)start the "somebody should have said something by now" clock.

        Re-armed rather than extended in place when CONNECT_PENDING arrives:
        that message means the deadline's *reason* changed - from "a machine
        should have replied" to "a human is being asked" - so it restarts from
        that moment with the longer budget, which is what makes the eventual
        message able to name the right cause.
        """

        async def watchdog() -> None:
            await asyncio.sleep(timeout)
            if self._answer_received:
                return
            if self._host_is_asking:
                logger.warning(
                    "No answer from %s within %.0fs (the host was showing its confirmation "
                    "prompt - it never came back with a verdict)",
                    self.target_id,
                    timeout,
                )
                self._set_status("failed", "Хост не подтвердил подключение.")
                return
            logger.warning(
                "No answer from %s within %.0fs (offer sent, no CONNECT_PENDING received - "
                "the host never picked the offer up)",
                self.target_id,
                timeout,
            )
            self._set_status("failed", "Хост не отвечает. Проверь ID и что устройство в сети.")

        self._cancel_watchdog()
        self._watchdog = asyncio.ensure_future(watchdog())

    def _arm_ice_watchdog(self) -> None:
        """The third distinct failure: the answer arrived and was applied, but
        the connection never came up. Worth telling apart from the two above -
        it means the two peers found each other and could not build a path,
        which is a network/NAT problem, not a wrong ID or an unattended host.
        """

        async def watchdog() -> None:
            await asyncio.sleep(_ICE_TIMEOUT)
            pc = self._pc
            if pc is None or pc.connectionState == "connected":
                return
            logger.warning(
                "Answer applied but ICE never reached 'connected' within %.0fs "
                "(connection=%s, ice=%s)",
                _ICE_TIMEOUT,
                pc.connectionState,
                pc.iceConnectionState,
            )
            self._set_status("failed", "Не удалось установить прямое соединение.")

        self._cancel_watchdog()
        self._watchdog = asyncio.ensure_future(watchdog())

    async def start(self) -> None:
        """Register with the signaling server and call the host.

        Bugfix (project plan, stage 7.1): a double-click on "Подключиться"
        (or "Назад" clicked mid-connect - see app/gui/connect_screen.py)
        used to call ``stop()`` on this exact instance while this coroutine
        was still awaiting the signaling handshake below, tearing down the
        state the next line was about to read and crashing with
        ``AttributeError: 'NoneType' object has no attribute
        'ice_servers_payload'``.

        ``subscription`` (the local variable) stays a valid reference
        throughout regardless of what happens to ``self._subscription`` - the
        ``self._subscription is not subscription`` checks below are what
        detect "we were stopped/replaced concurrently" and bail out quietly
        instead of touching now-stale state. At stage 9З the connection became
        shared and stopped being this session's to replace, so the token being
        compared is the subscription rather than the client; every check keeps
        the meaning it had, and one of them gains importance - see the one
        after ICE gathering.
        """
        handlers: dict[MessageType, Handler] = {}
        subscription = self.hub.subscribe("controller", handlers)
        self._subscription = subscription
        subscription.on_signaling_lost = self._on_signaling_lost
        subscription.on_registration_rejected = self._on_registration_rejected
        try:
            await self.hub.ensure_connected()
        except (OSError, websockets.ConnectionClosed):
            # A concurrent stop() used to close this exact signaling
            # connection while connect() was in flight; the socket belongs to
            # the hub now, so what this catches is narrower but still real -
            # we were stopped or replaced while the hub was connecting. Only
            # swallow it if that's really what happened; a genuine network
            # failure while nobody asked to stop should still be visible.
            if self._subscription is not subscription:
                return
            raise
        except RegistrationRejected as exc:
            # Project plan, stage 8А: this device_id is already live under
            # a different key - impossible before stable per-device IDs.
            if self._subscription is not subscription:
                return
            self._set_status("failed", exc.message)
            return
        if self._subscription is not subscription:
            return

        # Session-start safety net (project plan, stage 9Н): refresh
        # already-stale-or-nearly-so credentials before building the
        # configuration the peer connection will use. Bounded and
        # best-effort - see ensure_fresh_ice_servers's own docstring for why
        # this must never block or fail the session. Reads self.hub's live
        # payload, not subscription.ice_servers_payload - the latter is a
        # snapshot frozen at subscribe() time (see SignalingSubscription's
        # docstring) and would never see a refreshed payload land.
        await self.hub.ensure_fresh_ice_servers()
        if self._subscription is not subscription:
            return
        self._setup_peer_connection(build_rtc_configuration(self.hub.ice_servers_payload))
        assert self._pc is not None
        pc = self._pc

        async def on_answer(message: SignalingMessage) -> None:
            self._answer_received = True
            payload = SDPPayload.model_validate(message.payload)
            await pc.setRemoteDescription(RTCSessionDescription(sdp=payload.sdp, type=payload.type))
            logger.info("Answer applied, connection is being established.")
            # Hand the clock over: from here the question is no longer
            # "will anyone reply" but "will ICE converge".
            self._arm_ice_watchdog()

        async def on_peer_unavailable(_message: SignalingMessage) -> None:
            logger.error("Host %s is not reachable via the signaling server.", self.target_id)
            self._cancel_watchdog()
            self._set_status("failed", "Устройство с таким ID не в сети.")

        async def on_connect_pending(_message: SignalingMessage) -> None:
            self._host_is_asking = True
            self._arm_answer_watchdog(_ANSWER_TIMEOUT_PENDING)
            self._set_status("pending", "Ждём подтверждения на хосте...")

        async def on_connect_declined(message: SignalingMessage) -> None:
            payload = ConnectDeclinedPayload.model_validate(message.payload)
            self._cancel_watchdog()
            self._set_status(
                "failed", _DECLINE_MESSAGES.get(payload.reason, "Подключение отклонено.")
            )

        async def on_error(message: SignalingMessage) -> None:
            # Without this, an ERROR from the server (e.g. the rate limiter
            # in signaling-server/app/rate_limiter.py rejecting an OFFER)
            # went completely unhandled and the caller was left stuck on
            # "Ждём ответа от хоста..." forever. The hub routes ERROR here
            # whenever a controller attempt is live, for this reason.
            payload = ErrorPayload.model_validate(message.payload)
            self._cancel_watchdog()
            self._set_status("failed", payload.message)

        handlers.update(
            {
                MessageType.ANSWER: on_answer,
                MessageType.PEER_UNAVAILABLE: on_peer_unavailable,
                MessageType.CONNECT_PENDING: on_connect_pending,
                MessageType.CONNECT_DECLINED: on_connect_declined,
                MessageType.ERROR: on_error,
            }
        )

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

        # The most load-bearing of these checks (project plan, stage 9З): ICE
        # gathering above takes seconds, which is plenty of time for "Назад"
        # or a second attempt to have superseded this one. It used to be
        # backstopped by the send simply failing on a socket stop() had
        # closed; the shared connection stays open, so without this check an
        # abandoned attempt's offer would now really go out. (The send would
        # raise SubscriptionExpired even so - this is the quiet, expected
        # path, that is the alarm.)
        if self._subscription is not subscription:
            return

        assert pc.localDescription is not None
        self._set_status("connecting", "Ждём ответа от хоста...")
        await subscription.send_offer(self.target_id, pc.localDescription.sdp)
        logger.info("Offer sent to %s, waiting for an answer ...", self.target_id)
        self._arm_answer_watchdog(_ANSWER_TIMEOUT)

    async def stop(self) -> None:
        # Released first, synchronously, before this method's first await -
        # the contract SignalingHub relies on (project plan, stage 9З). It is
        # what makes "is a controller subscription active?" - which decides
        # where an incoming ERROR goes - a question with no ambiguous window
        # between "stopping" and "stopped". It also expires the token, so any
        # stale coroutine from this attempt that wakes up mid-teardown and
        # tries to send raises SubscriptionExpired instead of talking to a
        # connection that is still very much open.
        subscription = self._subscription
        self._subscription = None
        if subscription is not None:
            self.hub.unsubscribe(subscription)
        self._cancel_watchdog()
        # Cancelled *before* pc.close() - see _trust_task's own comment for
        # why (project plan, stage 8Б); _auth_task (stage 8Е) needs the same
        # treatment now that it can wait on a human via on_password_required.
        for task in (self._trust_task, self._auth_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        # start() may not have reached _setup_peer_connection() yet if
        # stop()/close() races a concurrent connection attempt still
        # awaiting the signaling handshake (project plan, stage 7.0 -
        # before this, self._pc always existed since __init__ built it
        # synchronously) - releasing the subscription alone is enough then.
        if self._pc is not None:
            await self._pc.close()
        if self._owns_hub:
            await self.hub.close()
