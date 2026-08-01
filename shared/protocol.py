"""Shared signaling protocol definitions.

Single source of truth for the message format exchanged over the
signaling-server's WebSocket connection. Both ``signaling-server`` and
``client`` depend on this module (see each module's ``pyproject.toml``,
which pulls it in as an editable path dependency on the sibling ``shared/``
directory).
"""

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel

PUBLIC_KEY_FINGERPRINT_QUERY_PARAM = "public_key_fingerprint"
"""Query parameter on the ``/ws/{device_id}`` connection URL (project plan,
stage 8А) - the connecting device's public-key fingerprint
(``DeviceIdentity.fingerprint()``, ``client/app/identity.py``), used by
``ConnectionManager.register()`` to tell a legitimate reconnect of the same
device apart from a different device trying to grab a live device_id.

Not a ``SignalingMessage`` payload field like everything else in this file:
registration happens implicitly when the WebSocket connects (there's no
client-sent REGISTER message today, only the server's REGISTER *ack*), and
the fingerprint has to be known *before* the server decides whether to
evict the existing connection - waiting for a first client message before
registering would risk hanging forever against a not-yet-updated client
that never sends one (this server can be redeployed - stage 8Д - ahead of
every client instance in the field). A URL query parameter carries it
without changing that timing at all; optional/absent means "no fingerprint"
(an older client), same as before this field existed.
"""


class MessageType(StrEnum):
    """Kinds of messages exchanged over ``/ws/{device_id}``."""

    REGISTER = "register"
    OFFER = "offer"
    ANSWER = "answer"
    ICE_CANDIDATE = "ice_candidate"
    PEER_UNAVAILABLE = "peer_unavailable"
    ERROR = "error"
    CONNECT_PENDING = "connect_pending"
    CONNECT_DECLINED = "connect_declined"


class SignalingMessage(BaseModel):
    """Envelope for every message sent over the signaling WebSocket.

    The signaling server only looks at ``type``/``sender_id``/``target_id``
    to route messages - it never inspects ``payload``, so that field stays
    an untyped dict here. Callers that need to read a payload's contents
    (i.e. the client) validate it against one of the payload models below,
    picked based on ``type``.
    """

    type: MessageType
    sender_id: str
    target_id: str | None = None
    payload: dict[str, Any] | None = None


class IceServerEntry(BaseModel):
    """One ICE server, mirroring aiortc's ``RTCIceServer`` fields.

    ``username``/``credential`` are only set for TURN entries (coturn
    use-auth-secret credentials minted by
    ``signaling-server/app/turn_credentials.py``) - a plain STUN entry
    carries neither.
    """

    urls: list[str]
    username: str | None = None
    credential: str | None = None


class IceServersPayload(BaseModel):
    """Payload attached to a REGISTER ack (project plan, stage 7.0; ``ttl_seconds``
    and re-issuance added stage 9Н).

    Lists the ICE servers the device should use when building its
    ``RTCConfiguration`` - STUN is always present, TURN only if the signaling
    server has ``KDDESK_TURN_URLS``/``KDDESK_TURN_SECRET`` configured (see
    signaling-server/app/config.py).

    TURN credentials are coturn ``use-auth-secret`` HMAC-SHA1 values with a
    TTL (``KDDESK_TURN_TTL_SECONDS``, default 3600s) - they expire, and
    before stage 9З the constant signaling-socket reconnects that were
    themselves a bug (project plan, 9З) incidentally kept re-registering and
    handing out fresh ones. Now that the signaling connection is stable for
    hours, a process left running past the TTL keeps the *first* credentials
    it was ever given, and TURN starts refusing relay sessions. ``ttl_seconds``
    - the credentials' lifetime in seconds from the moment this payload is
    received, ``None`` if TURN isn't configured or the server predates this
    field - is what lets the client know when to ask again: not a fixed
    one-shot delivery tied to registration, but reissuable by sending another
    ``REGISTER`` over the same, already-open connection (no new
    ``MessageType`` - see ``signaling-server/app/main.py``'s message loop).
    A client that never re-registers still works exactly as before; a client
    talking to an older server that never sends ``ttl_seconds`` simply never
    asks again, and keeps using its original (eventually stale) credentials -
    both directions stay compatible.
    """

    servers: list[IceServerEntry]
    ttl_seconds: int | None = None


class SDPPayload(BaseModel):
    """Payload of ``offer``/``answer`` messages."""

    sdp: str
    type: Literal["offer", "answer"]


class IceCandidatePayload(BaseModel):
    """Payload of ``ice_candidate`` messages.

    # TODO(mvp): Not sent by the current host.py/controller.py flow. The
    # installed aiortc version (1.14) does not emit per-candidate events
    # during ICE gathering (unlike browsers' RTCPeerConnection.onicecandidate)
    # - see rtcicetransport.py / rtcpeerconnection.py, which only expose
    # addIceCandidate()/getLocalCandidates(), no "icecandidate" event. All
    # local candidates end up embedded directly in the SDP once
    # iceGatheringState == "complete", so offer/answer already carry them.
    # This payload/message type is kept for protocol completeness (e.g. a
    # future browser-based controller using real trickle ICE).
    """

    candidate: str
    sdp_mid: str | None = None
    sdp_mline_index: int | None = None


class PeerUnavailablePayload(BaseModel):
    """Payload of ``peer_unavailable`` messages sent back to a sender."""

    target_id: str


class ErrorPayload(BaseModel):
    """Payload of ``error`` messages."""

    message: str


class ConnectDeclinedPayload(BaseModel):
    """Payload of ``connect_declined`` messages sent back to the controller
    whose offer was rejected - either the host's user said no (or ignored
    the confirmation popup until it timed out), the host was already busy
    with another controller, or (project plan, stage 8Б) the host isn't
    currently accepting strangers at all (nobody has clicked "Начать"/set a
    password yet - only trusted devices can get in at that point).
    ``connect_pending`` (sent right before the popup appears) has no
    payload - it's just the envelope."""

    reason: Literal["declined", "timeout", "busy", "not_accepting"]


class InputEvent(BaseModel):
    """Wire format sent as raw JSON over the WebRTC input DataChannel.

    NOT a ``SignalingMessage`` payload - this never touches the signaling
    WebSocket. The controller's DataChannel and the host's
    ``channel.on("message")`` handler exchange this directly as JSON.

    ``mouse_down``/``mouse_up`` are separate events (rather than a single
    ``mouse_click``) so drag gestures (press, move, release) are possible -
    a single click-only event can't express holding a button while moving.

    ``key_down``/``key_up`` carry two independent representations (project
    plan, stage 7К):

    - ``scan_code``/``virtual_key``/``extended`` - positional, from the
      controller's Windows low-level keyboard hook
      (``client/app/input/keyboard_hook.py``) when it's active. This is the
      preferred form whenever present: the *position* of the key travels
      over the wire, and the host's own keyboard layout decides what
      character that position produces - deliberately, so a Cyrillic-layout
      controller typing on a Latin-layout host (or vice versa) still
      produces the character the user is looking at on the host's screen,
      the same default AnyDesk uses.
    - ``key`` - the older, name-based form (e.g. "A", "Enter", "Ctrl") from
      plain Qt key events - used whenever the hook isn't available (non-
      Windows controller, or the hook failed to install).

    A given event carries one or the other, never a meaningful mix -
    ``host_session.py``'s ``_dispatch_input_event`` prefers ``scan_code``
    when present and falls back to ``key`` otherwise.
    """

    type: Literal["mouse_move", "mouse_down", "mouse_up", "key_down", "key_up", "scroll"]
    x: float | None = None  # normalized 0.0-1.0, for mouse_move/mouse_down/mouse_up/scroll
    y: float | None = None
    button: Literal["left", "right", "middle"] | None = None  # mouse_down/mouse_up
    key: str | None = None  # key_down/key_up fallback - see client/app/input/ for the name table
    scan_code: int | None = None  # key_down/key_up - positional, Windows hardware scan code
    virtual_key: int | None = None  # key_down/key_up - Windows VK code (best-effort on non-Windows)
    extended: bool | None = None  # key_down/key_up - E0-prefixed scan code (arrows, right Ctrl/Alt)
    scroll_dy: float | None = None  # scroll only; sign = direction, magnitude = "notches"


class AuthMessage(BaseModel):
    """Wire format sent as raw JSON over the WebRTC "auth" DataChannel.

    NOT a ``SignalingMessage`` payload - like ``InputEvent``, this never
    touches the signaling WebSocket, and is never seen by the signaling
    server at all. See ``client/app/webrtc/verification.py`` for how
    ``hmac`` is computed and why a plain hex string (no separate "role"
    field needed here - the role is baked into the HMAC's signed data, not
    the wire envelope) is enough to prove both sides know the same password
    without ever sending it.

    Sequential, not simultaneous (project plan, stage 8Е) - the controller
    no longer necessarily has a password queued up front (the field on the
    "Подключиться" screen is optional now), so the host asks for one only
    when it actually needs it: ``"password_required"`` (host -> controller,
    ``attempts_remaining`` counts down 3, 2, 1, then the host locks out
    instead of asking a fourth time - see
    ``client/app/webrtc/password_lockout.py``) followed by ``"hmac"``
    (controller -> host, the guess) and, if it matched, another
    ``"hmac"`` (host -> controller, proving it too knows the password -
    unweakened by going sequential, since an HMAC doesn't leak the password
    regardless of send order). A trust-candidate connection (see
    ``HostSession._is_trust_candidate``) never sees this channel do
    anything at all - the "trust" channel decides its fate exclusively.

    NOT wire-compatible with the pre-8Е shape (a bare ``{"hmac": ...}``,
    no ``type``) - a build from before this stage and one from after it
    cannot complete a password-verified connection with each other.
    """

    type: Literal["password_required", "hmac"]
    hmac: str | None = None  # "hmac" only
    # "password_required" only - includes the attempt currently being
    # requested (counts down 3, 2, 1, then the host locks out instead of
    # sending a fourth "password_required" - never sent as 0).
    attempts_remaining: int | None = None


class TrustMessage(BaseModel):
    """Wire format sent as raw JSON over the WebRTC "trust" DataChannel
    (project plan, stage 8Б).

    NOT a ``SignalingMessage`` payload - like the other DataChannel wire
    formats in this file, never touches the signaling WebSocket.

    A separate channel from "auth" (not a new case squeezed into
    ``AuthMessage``) because this protocol is sequential rather than
    simultaneous: the host must send a fresh ``"challenge"`` first (the
    controller can't sign anything before receiving it), and unlike "auth"
    there's a second host->controller message (``"granted"``) too - mixing
    that into "auth"'s one-shape-per-channel exchange would either need a
    discriminator there as well or risk breaking the already-working
    password path while retrofitting it. One envelope with a ``type`` tag
    here instead (same pattern as ``InputEvent``'s one model covering
    several event shapes) rather than three separate classes, since exactly
    one of the three ever flows in a given message and callers already have
    to switch on ``type`` to know which fields are meaningful.

    Sequence: host sends ``"challenge"`` the moment the channel opens (for
    *any* controller_id - the host doesn't know whether an offer's sender
    is trusted from the network layer alone, only its local
    ``TrustStore``); the controller, if it wants to attempt trusted auth
    (always - it's cheap, and it doesn't know in advance whether the host
    trusts it either), signs ``challenge + fp_host + fp_controller``
    (:func:`app.webrtc.verification.trust_signed_bytes`) with its Ed25519
    key and replies with ``"response"``; the host verifies the signature
    against its own observed fingerprints *and* checks the sent
    ``public_key``'s hash against the fingerprint it has on record for that
    device_id in ``TrustStore`` - only then does it reply ``"granted"``.
    Binding the signature to fingerprints actually observed on each side is
    the same MITM defense the password path's HMAC provides (see
    ``trust_signed_bytes``'s docstring) - trust adds *who* can skip the
    password/popup, not a weaker channel integrity guarantee.

    ``challenge`` is freshly random per connection attempt (a new
    ``RTCPeerConnection``/channel each time) - a signature captured from an
    earlier session can't be replayed into a new one, since it was computed
    over a challenge value that will never repeat.
    """

    type: Literal["challenge", "response", "granted"]
    challenge: str | None = None  # "challenge" only - hex-encoded random nonce
    public_key: str | None = None  # "response" only - hex-encoded raw Ed25519 public key
    signature: str | None = None  # "response" only - hex-encoded signature


class SessionEndMessage(BaseModel):
    """Wire format sent as raw JSON over the WebRTC "control" DataChannel.

    NOT a ``SignalingMessage`` payload - like ``InputEvent``/``AuthMessage``,
    this never touches the signaling WebSocket. The host sends exactly one
    of these to the controller right before closing the connection, so the
    controller can tell *why* apart from "the connection just died" - the
    reasons need different reactions:

    - ``"stopped"`` (project plan, stage 6A bugfix) - the host pressed
      "Остановить" on an already-established session. Doesn't count as a
      failure (``ControllerSession.host_ended_session``); ``"cancel"`` and
      ``"reconnect"`` are both wrong reactions here (see 6A's own decision).
    - ``"wrong_password"`` (project plan, stage 8Е) - the controller
      exhausted its password attempts (see ``password_lockout.py``).
    - ``"trust_failed"`` (project plan, stage 8Е) - a claimed-trusted
      device_id failed the "trust" channel's signature/key check; falling
      back to the password path here is deliberately not offered (see
      ``HostSession._reject_trust_candidate``'s docstring) - the connection
      is simply refused.

    ``"wrong_password"``/``"trust_failed"`` both set
    ``ControllerSession.auth_failed`` - the host explicitly refused this
    connection rather than ending one already in progress, so unlike
    ``"stopped"`` there is nothing for a reconnect to retry (see
    ``ReconnectingController``'s ``should_reconnect`` guard).

    Delivering this over the already-open DataChannel (rather than through
    the signaling server) means it still arrives even if the controller has
    lost its signaling connection, since the DataChannel is independent of
    it.
    """

    reason: Literal["stopped", "wrong_password", "trust_failed"]
