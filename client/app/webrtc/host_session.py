"""Reusable host-side WebRTC session.

Registers on the signaling server, accepts incoming offers, shares the
screen, and (if allowed) accepts remote control input. This is the same
logic that used to be inline in app/host.py - it now lives here so both the
console entry point (app/host.py) and the GUI (app/gui/host_screen.py) can
use it without duplicating the connection/negotiation code.
"""

import asyncio
import contextlib
import hashlib
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Literal

import websockets
from aiortc import (
    InvalidStateError,
    RTCConfiguration,
    RTCDataChannel,
    RTCPeerConnection,
    RTCSessionDescription,
)
from protocol import (
    AuthMessage,
    InputEvent,
    MessageType,
    SDPPayload,
    SessionEndMessage,
    SignalingMessage,
    TrustMessage,
)
from pydantic import ValidationError

from app.identity import DeviceIdentity, verify_signature
from app.input.base import InputInjector
from app.input.factory import create_input_injector
from app.session_password import generate_session_password
from app.trust import TrustStore, short_fingerprint
from app.webrtc.channel_trace import trace_channel
from app.webrtc.codec_tuning import apply_codec_tuning, log_and_get_pair_type, set_bitrate_ceiling
from app.webrtc.ice_config import build_rtc_configuration
from app.webrtc.password_lockout import PasswordLockout
from app.webrtc.signaling import RegistrationRejected
from app.webrtc.signaling_hub import SignalingHub, SignalingSubscription
from app.webrtc.track import ScreenShareTrack
from app.webrtc.verification import (
    build_auth_message,
    derive_session_key,
    extract_fingerprint,
    trust_signed_bytes,
    verify_auth_message,
)

logger = logging.getLogger(__name__)

_CONFIRMATION_TIMEOUT = 30.0
_AUTH_TIMEOUT = 10.0
_TRUST_TIMEOUT = 10.0
# Project plan, stage 8Е: a human needs real time to see the dialog and
# type a password - the machine-speed _AUTH_TIMEOUT above is only used for
# the actual HMAC round trip once something has been submitted.
_PASSWORD_PROMPT_TIMEOUT = 60.0
_MAX_PASSWORD_ATTEMPTS = 3
# Project plan, stage 8Ж: how long _run_trust_check will wait for _run_auth's
# outcome before giving up on recording history for an untrusted candidate
# (see _run_trust_check's own comment). Worst case for _run_auth itself is
# _MAX_PASSWORD_ATTEMPTS rounds, each up to _PASSWORD_PROMPT_TIMEOUT (human
# typing) plus _AUTH_TIMEOUT (the HMAC round trip, now including a scrypt
# derivation) - padded further so this is never the tighter deadline.
_MAX_AUTH_WAIT_FOR_HISTORY = (
    _MAX_PASSWORD_ATTEMPTS * (_PASSWORD_PROMPT_TIMEOUT + _AUTH_TIMEOUT) + 30.0
)
# Project plan, stage 9З: how long a connection may sit between "Answer sent"
# and "connected" before the host gives its single session slot back.
#
# On every successful session in the logs that gap is 2-3 seconds. aioice only
# declares ICE failed after roughly 60, and a pc stuck in "connecting" (ICE
# never converged, but never gave up either) reaches neither "failed" nor
# "closed" - so the connectionstatechange handler, the only thing that used to
# free the slot, never ran and the host answered every later offer with "busy"
# until the app was restarted. 20 s is ~7x the observed success time and well
# short of 60, so the slot comes back before a user starts reaching for the
# restart. See _arm_connect_watchdog for why the human at the confirmation
# prompt is not on this clock.
_CONNECT_TIMEOUT = 20.0

_DeclineReason = Literal["declined", "timeout", "busy", "not_accepting"]

# Status values passed to HostSession.on_status_change(status, detail):
#   "waiting"        - registered with the server, no active controller
#   "pending"        - an incoming offer is waiting on the confirmation popup
#                      (detail = the requesting controller's device_id)
#   "connected"      - a controller is connected and E2EE-verified via the
#                      password path (detail = its device_id)
#   "connected_trusted" - same, but via the trusted-signature path (project
#                      plan, stage 8Б) - no password/popup involved; the GUI
#                      shows the dismissible "trusted device connected"
#                      banner for this one, not for plain "connected"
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

    ``allow_control``/``require_confirmation``/``password`` are plain
    public attributes rather than constructor arguments set once - the
    GUI's checkboxes/Start-Stop toggle them live. ``password`` in
    particular (project plan, stage 8Б) starts as ``None`` and is only set
    once the user clicks "Начать" - see the class-owning-lifetime change
    below for why that's no longer the same moment this object is created.

    Security model (project plan, stage 5): the password is never sent over
    the network in any form, plain or hashed - it only seeds an HMAC each
    side computes locally over the DTLS certificate fingerprints it
    observes in the SDP (see app/webrtc/verification.py). Until that
    handshake succeeds over the "auth" DataChannel, this session sends
    black frames instead of the real screen (``ScreenShareTrack.verified``)
    and ignores every input event, so a wrong password - or a signaling
    server tampering with the SDP in transit - can't leak or control
    anything real even for the brief moment negotiation takes.

    Ownership/lifetime (project plan, stage 8Б, merged with 8В): a
    ``HostSession`` is now created **once**, in ``app/gui/__main__.py``,
    and registers with the signaling server immediately at app launch - not
    lazily by ``HostScreen`` on "Начать" any more. This is what lets
    trusted devices (see ``TrustStore``) connect at any time, independent
    of whether the user ever opened the host screen or clicked "Начать" at
    all. ``HostScreen`` is a *view* onto this shared, already-running
    session, not its owner: "Начать" just sets ``password``, "Остановить"
    clears it (and drops any active P2P session), and navigating away
    ("Назад") no longer calls :meth:`shutdown` - the registration has to
    keep living in the background. Real full shutdown only happens once,
    at process exit (``app/gui/__main__.py``'s ``aboutToQuit``).

    Two independent access layers (project plan, stage 8Б):

    - **Strangers**: only admitted while ``password`` is set (i.e. the user
      has clicked "Начать") - gated by :meth:`_try_admit_stranger` (the
      confirmation popup + the "auth" channel's password-HMAC check,
      exactly as before this stage).
    - **Trusted devices** (``TrustStore``): admitted at any time, via
      challenge-response signature over the new "trust" DataChannel (see
      :meth:`_run_trust_check`) - no password, no popup. If that check fails
      for a device_id that *claimed* to be a known trusted one (bad
      signature, a different key, or no response in time - see
      ``TrustStore.flag_key_changed``), the connection is refused outright
      (project plan, stage 8Е - see :meth:`_reject_trust_candidate`'s
      docstring for why falling back to the password path here is
      deliberately not offered). Ordinary strangers (never claimed as
      trusted) never touch that path at all.

    # TODO(config): the password lives only in this process's memory and is
    # never persisted - if a config file is ever added, a saved password
    # must be stored as an argon2/bcrypt hash, never plaintext. There's
    # nothing to hash today because there's nothing written to disk today.
    """

    def __init__(
        self,
        server: str,
        identity: DeviceIdentity,
        trust_store: TrustStore,
        password: str | None = None,
        session_password: str | None = None,
        hub: SignalingHub | None = None,
    ) -> None:
        self.server = server
        self._identity = identity
        self.device_id = identity.device_id
        self._trust_store = trust_store
        # Project plan, stage 9З: the signaling connection belongs to the hub,
        # never to a session. Passing one in is how the GUI guarantees the
        # whole process shares a single connection - the host publishes it as
        # `self.hub` and every controller attempt is built from that one (see
        # app/gui/connect_screen.py). Building a private one when none is
        # given keeps the single-role entry points (app/host.py, and every
        # test that constructs a session directly) working untouched; only
        # then does this session own it and close it in shutdown().
        self.hub = hub if hub is not None else SignalingHub(server, identity)
        self._owns_hub = hub is None
        # Whether strangers are admitted right now - None means "not
        # accepting" (before "Начать", or after "Остановить"); when set, its
        # value is always self.session_password (see below). Mutated live by
        # HostScreen, not a constructor-only setting - see class docstring.
        self.password = password
        # The one password this process ever hands out, generated once
        # (project plan, stage 8Ж - see app/session_password.py) and never
        # regenerated for this object's whole lifetime, unlike `password`
        # above which toggles freely. Kept separate from `password` so
        # "Начать" can just copy this fixed value into that gate instead of
        # reading GUI text input, and so the GUI can always display/copy it
        # regardless of whether the host is currently accepting strangers.
        self.session_password: str = (
            session_password if session_password is not None else generate_session_password()
        )
        self.allow_control = False
        self.require_confirmation = True

        self.on_status_change: StatusCallback | None = None
        self.on_connect_request: ConfirmCallback | None = None
        # Snapshot of the last _set_status() call - lets a view (HostScreen)
        # constructed *after* this session already reached some status
        # (project plan, stage 8Б - the session now outlives any one
        # screen) initialize itself correctly instead of assuming "just
        # started, nothing happened yet".
        self.current_status: tuple[str, str | None] = ("connecting", None)

        self._subscription: SignalingSubscription | None = None
        # Overwritten in start() once the signaling server's REGISTER ack is
        # known - this default (project plan,
        # stage 7.0) only applies for the brief window before that, and
        # matches today's behavior if the server never sends ICE config at
        # all (see app/webrtc/ice_config.py).
        self._ice_configuration: RTCConfiguration = build_rtc_configuration(None)
        self._pc: RTCPeerConnection | None = None
        self._track: ScreenShareTrack | None = None
        self._injector: InputInjector | None = None
        self._warned_no_control = False
        self._verified = False
        self._control_channel: RTCDataChannel | None = None
        # Project plan, stage 9З: frees the single session slot when a
        # connection never gets past "connecting" - see _CONNECT_TIMEOUT and
        # _arm_connect_watchdog.
        self._connect_watchdog: asyncio.Task[None] | None = None
        # When the pc currently holding the slot was created (time.monotonic).
        # Only read for logging, so a "busy" decline can say whether it's
        # turning away an offer for a healthy session or for a dead one.
        self._session_started_at: float | None = None
        # Cancelled explicitly in stop_session() *before* pc.close() - see
        # ControllerSession._trust_task's comment (project plan, stage 8Б)
        # for why a still-pending trust-check task was empirically found to
        # make pc.close() hang. _auth_task (project plan, stage 8Е) needs
        # the same treatment now that _run_auth can wait up to
        # _PASSWORD_PROMPT_TIMEOUT for a human to respond.
        self._trust_check_task: asyncio.Task[None] | None = None
        self._auth_task: asyncio.Task[None] | None = None
        # Set once per offer in _on_offer, read by _run_auth/_run_trust_check
        # (project plan, stage 8Е) - whether this connection was admitted by
        # skipping the popup/password gate entirely because the device_id
        # was already trusted at offer time (see _on_offer's own comment).
        self._is_trust_candidate = False
        # Project plan, stage 8Ж: lets _run_trust_check learn _run_auth's
        # outcome for an as-yet-untrusted candidate, so it can decide whether
        # to record connection history - see _run_trust_check's own comment
        # for why. Reset per connection in _teardown_connection; always
        # accessed through _auth_outcome_future()/_resolve_auth_outcome(),
        # never read/written directly, so it doesn't matter which of the two
        # tasks reaches it first.
        self._auth_outcome: asyncio.Future[bool] | None = None
        self._password_lockout = PasswordLockout()

    def _set_status(self, status: str, detail: str | None) -> None:
        self.current_status = (status, detail)
        if self.on_status_change is not None:
            self.on_status_change(status, detail)

    async def start(self) -> None:
        """Connect to the signaling server and start waiting for offers.

        Bugfix (project plan, stage 8Д.3): a live acceptance run logged an
        unhandled ``AttributeError: 'NoneType' object has no attribute
        'ice_servers_payload'`` right around registration - a shutdown
        submitted through the same ``AsyncBridge`` loop (e.g. the app
        quitting shortly after launch, while this coroutine was still
        awaiting the signaling handshake below) tore the session's state
        down mid-flight, and the next line used to read that attribute off
        the now-``None`` client. Identical to the bug ``ControllerSession
        .start()`` fixed at stage 7.1.

        The shape of the fix is unchanged at stage 9З, only what it compares
        against: ``subscription`` (the local variable) stays a valid
        reference regardless of what happens to ``self._subscription``, and
        the ``self._subscription is not subscription`` checks below detect
        "we were shut down concurrently" and bail out quietly instead of
        touching stale state. The token now changes per attempt in place of
        the client object, which no longer belongs to this session at all.
        """
        # Project plan, stage 9В: applied once per process, before the
        # first offer could possibly arrive - see codec_tuning.py's module
        # docstring for why this is a monkeypatch and not aiortc config.
        apply_codec_tuning()

        subscription = self.hub.subscribe("host", {MessageType.OFFER: self._on_offer})
        self._subscription = subscription
        subscription.on_signaling_lost = self._on_signaling_lost
        subscription.on_reconnected = self._on_reconnected
        subscription.on_registration_rejected = self._on_registration_rejected
        try:
            await self.hub.ensure_connected()
        except (OSError, websockets.ConnectionClosed) as exc:
            # Unlike ControllerSession.start()'s equivalent branch, this
            # does not re-raise on a genuine (non-race) failure: start() is
            # fire-and-forget via bridge.submit() (see app/gui/__main__.py),
            # so a raise here would only ever surface as "Unhandled error in
            # background task" - exactly the unexplained line the stage
            # 8Д.3 incident logged, with the host left in no particular
            # status at all. Reporting a proper "failed" status here is
            # what makes a genuine connection failure visible instead.
            if self._subscription is not subscription:
                return
            self._set_status("failed", str(exc))
            return
        except RegistrationRejected as exc:
            # Project plan, stage 8А: the signaling server refuses to hand
            # out a device_id that's already live under a different device's
            # key - impossible before that stage (device IDs used to be
            # single-use random strings), a real scenario now that they're
            # stable per device (see client/app/identity.py). The hub also
            # reports this through on_registration_rejected, for the case
            # where it happens later rather than right here.
            if self._subscription is not subscription:
                return
            self._set_status("failed", exc.message)
            return
        if self._subscription is not subscription:
            return
        # Session-start safety net (project plan, stage 9Н): refresh
        # already-stale-or-nearly-so credentials before building the
        # configuration a peer connection will use. Bounded and best-effort -
        # see ensure_fresh_ice_servers's own docstring for why this must
        # never block or fail the session.
        await self.hub.ensure_fresh_ice_servers()
        if self._subscription is not subscription:
            return
        self._ice_configuration = build_rtc_configuration(self.hub.ice_servers_payload)
        self._set_status("waiting", None)

    def _on_signaling_lost(self) -> None:
        if self._pc is None:
            self._set_status("signaling_lost", None)
        else:
            # An active P2P session doesn't depend on the signaling
            # WebSocket at all once negotiated - don't alarm the user with a
            # status change for something that isn't affecting their video.
            logger.warning(
                "Signaling connection lost while a controller is connected - "
                "the active session is unaffected; the hub is reconnecting in "
                "the background."
            )

    def _on_reconnected(self) -> None:
        """The other half of :meth:`_on_signaling_lost`.

        Called explicitly by the hub rather than inferred from the next
        incoming message: "signaling_lost" is a status a user is looking at,
        and nothing else would ever clear it on a host that is simply sitting
        idle waiting for offers.
        """
        self._ice_configuration = build_rtc_configuration(self.hub.ice_servers_payload)
        if self._pc is None:
            self._set_status("waiting", None)
        # else: an active session's status was never changed above, so there
        # is nothing to restore.

    def _on_registration_rejected(self, message: str) -> None:
        # Terminal (project plan, stage 8А/9З): the hub has stopped retrying,
        # so no further offer can ever arrive. An already-established P2P
        # session keeps running - it doesn't depend on signaling - but it
        # won't be reconnectable once it drops.
        self._set_status("failed", message)

    async def _decline(self, controller_id: str, reason: _DeclineReason) -> None:
        assert self._subscription is not None
        await self._subscription.send_connect_declined(controller_id, reason)

    async def _try_admit_stranger(self, controller_id: str) -> bool:
        """The gate ordinary strangers (project plan, stage 8Б - anyone not
        currently a trusted device) must pass before a ``pc`` is even
        created: is hosting-for-strangers active at all (``password``
        set - i.e. "Начать" was clicked), and, if so, does the confirmation
        popup approve it.

        Only ever called before a ``pc`` exists for this offer (project
        plan, stage 8Е - previously also called as a post-hoc fallback
        after a claimed-trusted device_id failed its trust-channel check;
        that fallback was removed, see ``_reject_trust_candidate``'s
        docstring for why), so declining here can always use the clean
        pre-answer ``connect_declined`` signaling message.
        """
        if self.password is None:
            logger.info("Declining %s: not currently accepting new connections.", controller_id)
            await self._decline(controller_id, "not_accepting")
            return False

        if not self.require_confirmation:
            return True

        assert self._subscription is not None
        await self._subscription.send_connect_pending(controller_id)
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
            return False
        return True

    async def _on_offer(self, message: SignalingMessage) -> None:
        controller_id = message.sender_id

        if self._pc is not None:
            # TODO(mvp): single active session only - proper reconnect /
            # multi-session support is future work (see project plan, stage 7).
            #
            # The state of the occupying session is logged too (stage 9З):
            # "a healthy session is in progress" and "a dead session is
            # squatting the slot" produced identical lines before, which is
            # what made the stuck-in-connecting bug so hard to recognise.
            age = (
                "unknown"
                if self._session_started_at is None
                else f"{time.monotonic() - self._session_started_at:.1f}s"
            )
            logger.warning(
                "Declining offer from %s: slot busy (occupant age=%s, state=%s, verified=%s)",
                controller_id,
                age,
                self._pc.connectionState,
                self._verified,
            )
            await self._decline(controller_id, "busy")
            return

        # Project plan, stage 8Б: a device_id this host already trusts
        # skips the popup/password gate entirely up front - whether it
        # actually *is* that trusted device (not just claiming its ID) is
        # decided cryptographically once the "trust" channel opens below
        # (_run_trust_check). Everyone else goes through the unchanged
        # stranger gate before a pc is even created, exactly as before this
        # stage.
        trust_record = self._trust_store.find(controller_id)
        is_trust_candidate = trust_record is not None and trust_record.trusted
        self._is_trust_candidate = is_trust_candidate

        # Project plan, stage 9И/9К: the *inputs* to this decision, not just
        # its outcome. `is_trust_candidate` is computed once here and read
        # for the rest of the session (_run_auth decides whether to ask for a
        # password at all; _run_trust_check decides whether a failed
        # signature means outright rejection), so a session that behaves
        # inexplicably almost always traces back to what this line saw.
        # Until now only the outcome was logged, which is exactly why the 9И
        # incident could be neither confirmed nor ruled out - in particular
        # the hypothesis that a "Удалить" click and an incoming offer raced,
        # leaving this reading a record that was about to disappear.
        locked_out = not is_trust_candidate and self._password_lockout.is_locked_out(controller_id)
        if is_trust_candidate:
            decision = "trust candidate"
        elif locked_out:
            decision = "stranger, locked out"
        else:
            decision = "stranger"
        logger.info(
            "Offer from %s: trust record %s -> %s",
            controller_id,
            (
                "not found"
                if trust_record is None
                else (
                    f"found (trusted={trust_record.trusted}, "
                    f"key_changed_warning={trust_record.key_changed_warning}, "
                    f"fingerprint={short_fingerprint(trust_record.public_key_fingerprint)})"
                )
            ),
            decision,
        )

        if not is_trust_candidate:
            # Project plan, stage 8Е: a device_id that already burned
            # through _MAX_PASSWORD_ATTEMPTS wrong guesses this recently
            # doesn't even get a popup - see password_lockout.py's docstring
            # for why this is defense-in-depth, not the primary barrier.
            if self._password_lockout.is_locked_out(controller_id):
                logger.warning("Declining %s: password attempt lockout in effect.", controller_id)
                await self._decline(controller_id, "declined")
                return
            if not await self._try_admit_stranger(controller_id):
                return

        logger.info("Offer accepted from %s", controller_id)
        pc = RTCPeerConnection(configuration=self._ice_configuration)
        self._pc = pc
        self._verified = False
        self._session_started_at = time.monotonic()

        @pc.on("connectionstatechange")
        async def on_connectionstatechange() -> None:
            logger.info("Connection state: %s", pc.connectionState)
            # Guard against a stale event: pyee schedules async handlers as
            # background tasks rather than awaiting them inline (see
            # pc.close() below), so this can fire *after* a newer pc has
            # already replaced this one (e.g. stop_session() followed
            # quickly by a new offer). Tearing down unconditionally would
            # wipe out the new, unrelated connection's state.
            if self._pc is not pc:
                return
            if pc.connectionState == "connected":
                self._cancel_connect_watchdog()
            elif pc.connectionState in ("closed", "failed", "disconnected"):
                await self._teardown_connection()

        @pc.on("iceconnectionstatechange")
        async def on_iceconnectionstatechange() -> None:
            logger.info("ICE connection state: %s", pc.iceConnectionState)

        @pc.on("datachannel")
        def on_datachannel(channel: RTCDataChannel) -> None:
            logger.info("Data channel received: %s", channel.label)
            if channel.label == "auth":
                self._wire_auth_channel(channel, pc, controller_id)
            elif channel.label == "trust":
                self._wire_trust_channel(channel, pc, controller_id)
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
        assert self._subscription is not None
        await self._subscription.send_answer(controller_id, pc.localDescription.sdp)
        logger.info("Answer sent to %s", controller_id)
        self._arm_connect_watchdog(pc, controller_id)

    def _arm_connect_watchdog(self, pc: RTCPeerConnection, controller_id: str) -> None:
        """Start the clock on this connection reaching "connected".

        Armed here, after the answer goes out, and deliberately not earlier:
        the confirmation prompt a human may sit in front of for as long as
        they like is handled by _try_admit_stranger, which runs *before* this
        pc is created at all. So the human is never on this clock by
        construction - don't reorder those two without revisiting this.
        """

        async def watchdog() -> None:
            await asyncio.sleep(_CONNECT_TIMEOUT)
            if self._pc is not pc or pc.connectionState == "connected":
                return
            logger.warning(
                "Connection from %s never reached 'connected' within %.0fs - freeing the session "
                "slot (connection=%s, ice=%s, gathering=%s, verified=%s)",
                controller_id,
                _CONNECT_TIMEOUT,
                pc.connectionState,
                pc.iceConnectionState,
                pc.iceGatheringState,
                self._verified,
            )
            await self.stop_session()

        self._cancel_connect_watchdog()
        self._connect_watchdog = asyncio.ensure_future(watchdog())

    def _cancel_connect_watchdog(self) -> None:
        watchdog = self._connect_watchdog
        self._connect_watchdog = None
        if watchdog is None or watchdog.done():
            return
        # The watchdog fires stop_session(), which reaches this method - never
        # cancel ourselves from inside our own body, or the CancelledError
        # lands on stop_session's next await and leaves the teardown half
        # done, which is exactly the stuck slot this was written to clear.
        if watchdog is asyncio.current_task():
            return
        watchdog.cancel()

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
            self._auth_task = asyncio.ensure_future(self._run_auth(channel, pc, controller_id))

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

    async def _close_pc_after_auth_failure(self, pc: RTCPeerConnection) -> None:
        """Closes ``pc`` the same safe way :meth:`stop_session` does -
        cancels a still-running ``_trust_check_task`` first (project plan,
        stage 8Е).

        A left-running trust-check task was already found once to make
        ``pc.close()`` hang indefinitely (see ``_trust_check_task``'s own
        comment in ``__init__``) - that fix cancelled it inside
        :meth:`stop_session`, but every failure branch in :meth:`_run_auth`
        used to close ``pc`` directly instead (:meth:`stop_session` cancels
        *and awaits* ``_auth_task`` too - impossible to do to yourself from
        inside your own coroutine, which is exactly what :meth:`_run_auth`
        is once it's running as ``_auth_task``). Confirmed by reproducing
        the exact same hang on the *controller* side of this exchange
        (``ControllerSession._close_pc_after_auth_failure``, same reasoning)
        from one of its own direct-close branches - fixed symmetrically
        here even though it happened not to reproduce on this side in
        testing, since the mechanism is identical.
        """
        if self._pc is not pc:
            return  # stale - a newer offer already replaced this attempt
        if self._trust_check_task is not None and not self._trust_check_task.done():
            self._trust_check_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._trust_check_task
        await pc.close()

    def _auth_outcome_future(self) -> "asyncio.Future[bool]":
        # Project plan, stage 8Ж: always the lazy-create path, for both the
        # resolving side (_run_auth) and the waiting side
        # (_run_trust_check) - whichever reaches this first creates it, so
        # there's no dependency on which of the two tasks runs first (see
        # _run_trust_check's own comment for why that mattered here).
        if self._auth_outcome is None:
            self._auth_outcome = asyncio.get_event_loop().create_future()
        return self._auth_outcome

    def _resolve_auth_outcome(self, succeeded: bool) -> None:
        future = self._auth_outcome_future()
        if not future.done():
            future.set_result(succeeded)

    async def _run_auth(
        self, channel: RTCDataChannel, pc: RTCPeerConnection, controller_id: str
    ) -> None:
        """Password-based E2EE verification over the "auth" DataChannel
        (project plan, stage 8Е rewrite - see ``AuthMessage``'s docstring
        in ``shared/protocol.py`` for the full sequence).

        Snapshotted once (project plan, stage 8Б): password is now a
        mutable attribute that "Остановить" can clear mid-await - using a
        local copy for the rest of this attempt is both the mypy-friendly
        way to narrow `str | None` across awaits and the behaviorally
        correct one (a consistent view of "the password this attempt is
        judged against", not whatever it happens to be the instant a
        message arrives).

        The whole body runs inside ``try/finally`` (project plan, stage 8Ж):
        ``_resolve_auth_outcome(False)`` in ``finally`` is the single point
        that guarantees ``_run_trust_check`` is never left waiting forever
        on this attempt's outcome - it fires on every ``return`` *and* on
        any unexpected exception, and is a no-op on the success path (which
        already resolved ``True`` first - ``_resolve_auth_outcome`` only
        acts on the first call). Scattering an explicit resolve call across
        each failure branch instead would silently miss any branch added
        later, or an exception this method doesn't currently anticipate.
        """
        try:
            password = self.password
            if password is None or self._is_trust_candidate:
                # Not currently accepting strangers, or this connection was
                # admitted purely as a trusted candidate (see _on_offer) - in
                # either case only the "trust" channel (wired unconditionally
                # alongside this one) can ever succeed here.
                return

            assert pc.localDescription is not None
            assert pc.remoteDescription is not None
            fp_host = extract_fingerprint(pc.localDescription.sdp)
            fp_controller = extract_fingerprint(pc.remoteDescription.sdp)
            if fp_host is None or fp_controller is None:
                logger.warning("No DTLS fingerprint found in SDP, refusing connection.")
                await self._close_pc_after_auth_failure(pc)
                return

            # Project plan, stage 8Ж: password is fixed for this whole call
            # (only "Остановить" can change it, which tears the connection
            # down anyway) - derive once here rather than per attempt inside
            # the loop below, so a retried wrong guess doesn't pay for scrypt
            # a second time for no security benefit. Run via to_thread - see
            # verification.py's module docstring for why this must never be
            # awaited directly on the event loop.
            derived_key = await asyncio.to_thread(
                derive_session_key, password, fp_host, fp_controller
            )

            received: asyncio.Future[AuthMessage] = asyncio.get_event_loop().create_future()

            @channel.on("message")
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
                if parsed.type == "hmac" and not received.done():
                    received.set_result(parsed)

            attempts_remaining = _MAX_PASSWORD_ATTEMPTS
            while True:
                try:
                    outgoing = AuthMessage(
                        type="password_required", attempts_remaining=attempts_remaining
                    ).model_dump_json()
                    trace_channel("->", "auth", outgoing, "password_required")
                    channel.send(outgoing)
                except InvalidStateError:
                    logger.debug("Auth channel closed before the handshake could start.")
                    return

                try:
                    attempt = await asyncio.wait_for(received, timeout=_PASSWORD_PROMPT_TIMEOUT)
                except TimeoutError:
                    # Project plan, stage 9К: the "[password]"/"[trust]" tags
                    # exist because the two channels' failures read
                    # identically in a log, and the 9И incident turned on
                    # knowing which of them actually fired. The counters were
                    # always separate (_reject_trust_candidate never touches
                    # _password_lockout) - only the text was ambiguous.
                    logger.warning(
                        "[password] %s never responded with a password attempt.", controller_id
                    )
                    await self._close_pc_after_auth_failure(pc)
                    return

                if attempt.hmac is not None and verify_auth_message(
                    "controller", attempt.hmac, derived_key, fp_host, fp_controller
                ):
                    own_hmac = build_auth_message("host", derived_key, fp_host, fp_controller)
                    with contextlib.suppress(InvalidStateError):
                        outgoing = AuthMessage(type="hmac", hmac=own_hmac).model_dump_json()
                        trace_channel("->", "auth", outgoing, "hmac")
                        channel.send(outgoing)
                    logger.info("E2EE verification with %s succeeded.", controller_id)
                    self._resolve_auth_outcome(True)
                    self._mark_verified(controller_id)
                    return

                attempts_remaining -= 1
                if attempts_remaining <= 0:
                    logger.warning(
                        "[password] E2EE verification with %s failed (wrong password) - "
                        "attempts exhausted, locking out.",
                        controller_id,
                    )
                    self._password_lockout.record_lockout(controller_id)
                    if (
                        self._control_channel is not None
                        and self._control_channel.readyState == "open"
                    ):
                        with contextlib.suppress(InvalidStateError):
                            self._control_channel.send(
                                SessionEndMessage(reason="wrong_password").model_dump_json()
                            )
                    await self._close_pc_after_auth_failure(pc)
                    return

                logger.warning(
                    "[password] E2EE verification with %s failed (wrong password), "
                    "%d attempt(s) remaining.",
                    controller_id,
                    attempts_remaining,
                )
                received = asyncio.get_event_loop().create_future()
        finally:
            self._resolve_auth_outcome(False)

    def _wire_trust_channel(
        self, channel: RTCDataChannel, pc: RTCPeerConnection, controller_id: str
    ) -> None:
        def start_trust_check() -> None:
            self._trust_check_task = asyncio.ensure_future(
                self._run_trust_check(channel, pc, controller_id)
            )

        if channel.readyState == "open":
            start_trust_check()
        else:
            channel.on("open", start_trust_check)

    async def _run_trust_check(
        self, channel: RTCDataChannel, pc: RTCPeerConnection, controller_id: str
    ) -> None:
        """Challenge-response over the "trust" DataChannel (project plan,
        stage 8Б) - see ``shared/protocol.py``'s ``TrustMessage`` docstring
        for the full sequence/reasoning. Runs unconditionally for every
        connection (not just ones ``_on_offer`` recognized as a trust
        candidate) since the host doesn't otherwise know in advance whether
        a device_id it's *never* seen before happens to reuse a key from an
        unrelated trusted entry - vanishingly unlikely, but the check itself
        is cheap and this way there's exactly one code path, not two.
        """
        assert pc.localDescription is not None
        assert pc.remoteDescription is not None
        fp_host = extract_fingerprint(pc.localDescription.sdp)
        fp_controller = extract_fingerprint(pc.remoteDescription.sdp)
        if fp_host is None or fp_controller is None:
            return  # _run_auth (wired independently) logs/handles this

        challenge = secrets.token_hex(16)
        try:
            outgoing = TrustMessage(type="challenge", challenge=challenge).model_dump_json()
            trace_channel("->", "trust", outgoing, "challenge")
            channel.send(outgoing)
        except InvalidStateError:
            return

        received: asyncio.Future[TrustMessage] = asyncio.get_event_loop().create_future()

        @channel.on("message")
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
            if parsed.type == "response" and not received.done():
                received.set_result(parsed)

        try:
            response = await asyncio.wait_for(received, timeout=_TRUST_TIMEOUT)
        except TimeoutError:
            if self._is_trust_candidate:
                # This connection's *only* path to verification was trust
                # (see _run_auth's own early exit for a trust candidate) -
                # silently returning here, like an ordinary stranger's trust
                # channel timing out does, would leave the session hanging
                # until nothing ever resolves it.
                await self._reject_trust_candidate(
                    controller_id, pc, "no response to trust challenge"
                )
            return
        if response.public_key is None or response.signature is None:
            return

        signed = trust_signed_bytes(challenge, fp_host, fp_controller)
        if not verify_signature(response.public_key, signed, response.signature):
            logger.warning("%s presented an invalid trust signature.", controller_id)
            if self._is_trust_candidate:
                await self._reject_trust_candidate(controller_id, pc, "invalid trust signature")
            return

        # A genuine signature - this really is the holder of this key,
        # regardless of whether it's currently trusted (admission for a
        # non-trusted candidate already happened via the popup/password
        # gate in _on_offer before this pc even existed - see
        # _try_admit_stranger - so recording history here doesn't bypass
        # anything).
        fingerprint = hashlib.sha256(bytes.fromhex(response.public_key)).hexdigest()
        record = self._trust_store.find(controller_id)

        if record is not None and record.trusted and fingerprint != record.public_key_fingerprint:
            logger.warning(
                "Trusted device %s presented a different key - downgrading trust.", controller_id
            )
            self._trust_store.flag_key_changed(
                controller_id, fingerprint, source="handshake:key-changed"
            )
            if self._is_trust_candidate:
                await self._reject_trust_candidate(controller_id, pc, "device key changed")
            return

        if record is not None and record.trusted:
            # Already-trusted device, key matches - this signature alone IS
            # a complete, successful authentication (no password involved,
            # no race with _run_auth to wait for) - record history and grant
            # access right now, exactly as before stage 8Ж (this branch was
            # never the buggy one - see the "not trusted" branch below for
            # what stage 8Ж actually fixed).
            self._trust_store.record_successful_session(
                controller_id, fingerprint, source="handshake:session-ok"
            )
            logger.info("Trusted-device verification succeeded for %s.", controller_id)
            with contextlib.suppress(InvalidStateError):
                outgoing = TrustMessage(type="granted").model_dump_json()
                trace_channel("->", "trust", outgoing, "granted")
                channel.send(outgoing)
            self._mark_verified(controller_id, via_trust=True)
            return

        # Not currently trusted - a valid signature only proves identity,
        # not admission; whether this connection is actually allowed at all
        # is entirely up to the password path (_run_auth), running
        # independently. Wait for its outcome before writing anything.
        #
        # Before stage 8Ж this recorded unconditionally right here (see the
        # removed "Deliberately unconditional" comment this replaces) - the
        # original stage 8Б reasoning was about the auth-vs-trust *race*
        # (this channel's sequential challenge-response used to finish
        # after the "auth" channel's simultaneous HMAC exchange, so caching
        # the fingerprint for _run_auth to pick up later never worked). That
        # reasoning was never about whether _run_auth actually *succeeded* -
        # it recorded history even for a stranger who went on to exhaust all
        # 3 password attempts and get locked out. Waiting for the real
        # outcome here fixes that without reintroducing the old race: unlike
        # the old cache-and-hope approach, _auth_outcome_future() is
        # resolved exactly once, deterministically, by _run_auth itself (see
        # its own try/finally), so it doesn't matter which of the two tasks
        # gets here first.
        try:
            auth_succeeded = await asyncio.wait_for(
                self._auth_outcome_future(), timeout=_MAX_AUTH_WAIT_FOR_HISTORY
            )
        except TimeoutError:
            logger.warning(
                "Auth outcome for %s never resolved within %.0fs - not recording "
                'history (this device will not appear under "Входящие" for this attempt).',
                controller_id,
                _MAX_AUTH_WAIT_FOR_HISTORY,
            )
            return
        if auth_succeeded:
            self._trust_store.record_successful_session(
                controller_id, fingerprint, source="handshake:session-ok"
            )

    def _mark_verified(self, controller_id: str, *, via_trust: bool = False) -> None:
        """Shared success path for both the password (``_run_auth``) and
        trusted-signature (``_run_trust_check``) routes - idempotent, since
        either could in principle resolve after the other already has.

        ``via_trust`` picks between the ``"connected"``/``"connected_trusted"``
        status strings (project plan, stage 8Б) - the GUI needs to tell
        them apart to decide whether to show the dismissible "trusted
        device connected" banner (only for the trust path - a
        password-verified stranger already went through the confirmation
        popup *before* connecting, a second notice would be redundant).

        Trust can *upgrade* an already-verified session (project plan, stage
        8Б followup): when a password is set ("Начать" was clicked) and a
        trusted device connects, both routes run and the "auth" channel's
        simultaneous HMAC exchange reliably wins the race to mark this
        verified as plain ``"connected"`` before the (sequential)
        challenge-response finishes. Letting the trust route promote that to
        ``"connected_trusted"`` afterwards is what makes the trusted banner
        appear for a device this host genuinely trusts, instead of it being
        shown as an ordinary connection purely because it also knew the
        password. Only ``via_trust`` upgrades, and only upward - a
        password-only session is never downgraded.
        """
        if self._verified:
            if via_trust and self.current_status[0] == "connected":
                self._set_status("connected_trusted", controller_id)
            return
        self._verified = True
        if self._track is not None:
            self._track.verified = True
        if self._pc is not None:
            # Project plan, stage 9В: the "auth" channel only reaches this
            # point once the underlying connection is actually usable, so
            # the ICE pair is settled by now.
            is_relay = log_and_get_pair_type(self._pc)
            set_bitrate_ceiling(is_relay)
        self._set_status("connected_trusted" if via_trust else "connected", controller_id)

    async def _reject_trust_candidate(
        self, controller_id: str, pc: RTCPeerConnection, reason: str
    ) -> None:
        """A claimed-trusted ``controller_id`` failed the "trust" channel's
        check (bad signature, changed key, or no response in time) - project
        plan, stage 8Е.

        Deliberately does NOT fall back to the password path (an earlier
        design did - see this stage's changelog entry for why it was
        removed): this connection was admitted by ``_on_offer`` skipping
        ``_try_admit_stranger`` entirely, precisely *because* it claimed a
        trusted device_id (see ``_on_offer``'s own comment). Falling back to
        password admission here would let anyone who merely knows or guesses
        a trusted device's ID reach a popup-free password prompt - worse
        than the ordinary stranger path, which always requires a human to
        explicitly approve the popup first. A genuine stranger who isn't
        claiming a trusted ID never reaches this method at all and is
        unaffected.
        """
        if self._pc is not pc:
            return  # stale - a newer offer already replaced this attempt
        # "[trust]" and the explicit reason (project plan, stage 9К): this and
        # the password failures above used to be indistinguishable at a glance,
        # and the reason string was already being passed in - it just never
        # reached the log.
        logger.warning(
            "[trust] Rejecting trust-candidate %s: %s (password attempts untouched - "
            "the trust challenge and the password lockout are separate counters)",
            controller_id,
            reason,
        )
        if self._control_channel is not None and self._control_channel.readyState == "open":
            with contextlib.suppress(InvalidStateError):
                self._control_channel.send(
                    SessionEndMessage(reason="trust_failed").model_dump_json()
                )
        # Runs as _trust_check_task - cancel the sibling _auth_task first
        # (same pc.close()-hang reasoning as _close_pc_after_auth_failure,
        # which this can't just call: that method cancels
        # _trust_check_task, which would be cancelling ourselves here). In
        # practice _run_auth already returns immediately for a trust
        # candidate (see its own self._is_trust_candidate check), so
        # _auth_task should already be done well before this point - this
        # is defense-in-depth, not something expected to ever fire.
        if self._auth_task is not None and not self._auth_task.done():
            self._auth_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._auth_task
        await pc.close()

    async def _teardown_connection(self) -> None:
        if self._track is not None:
            # pc.close() does not stop the tracks it was given, so the
            # screen capture backend (and any thread it owns, e.g. dxcam's)
            # must be stopped explicitly or the process would hang on exit.
            self._track.stop()
            self._track = None
        self._cancel_connect_watchdog()
        self._session_started_at = None
        self._pc = None
        self._control_channel = None
        self._injector = None
        self._warned_no_control = False
        self._verified = False
        self._trust_check_task = None
        self._auth_task = None
        self._is_trust_candidate = False
        self._auth_outcome = None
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
        # Cancelled *before* pc.close() - see _trust_check_task's own
        # comment for why (project plan, stage 8Б) - _auth_task (stage 8Е)
        # needs the same treatment now that it can wait up to
        # _PASSWORD_PROMPT_TIMEOUT for a human to respond.
        for task in (self._trust_check_task, self._auth_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if self._pc is not None:
            await self._pc.close()
        await self._teardown_connection()

    async def shutdown(self) -> None:
        """Fully stop: close any active connection and leave the signaling
        server. Project plan, stage 8Б: only called once now, at process
        exit (``app/gui/__main__.py``) - navigating away from the host
        screen ("Назад") no longer calls this, since the whole point of
        this stage is staying registered/listening for trusted devices in
        the background regardless of which screen is showing."""
        await self.stop_session()
        subscription = self._subscription
        self._subscription = None
        if subscription is not None:
            self.hub.unsubscribe(subscription)
        # Only if nobody handed us one: a hub passed in from outside is
        # shared with the controller side and belongs to whoever built it
        # (app/gui/__main__.py closes it at process exit).
        if self._owns_hub:
            await self.hub.close()
