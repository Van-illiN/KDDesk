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
    """Payload attached to the REGISTER ack (project plan, stage 7.0).

    Lists the ICE servers the newly-registered device should use when
    building its ``RTCConfiguration`` - STUN is always present, TURN only
    if the signaling server has ``KDDESK_TURN_URLS``/``KDDESK_TURN_SECRET``
    configured (see signaling-server/app/config.py). Reusing REGISTER's
    existing payload field instead of adding a new ``MessageType`` keeps
    this a one-shot delivery tied to registration, which is all a client
    needs - it only has to know the server's address, not track ICE config
    changes over a connection's lifetime.
    """

    servers: list[IceServerEntry]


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
    the confirmation popup until it timed out), or the host was already
    busy with another controller. ``connect_pending`` (sent right before
    the popup appears) has no payload - it's just the envelope."""

    reason: Literal["declined", "timeout", "busy"]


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
    server at all. Each side sends exactly one of these right after the
    "auth" channel opens and verifies the other side's value; see
    ``client/app/webrtc/verification.py`` for how ``hmac`` is computed and
    why a plain hex string (no separate "role" field needed here - the role
    is baked into the HMAC's signed data, not the wire envelope) is enough
    to prove both sides know the same password without ever sending it.
    """

    hmac: str


class SessionEndMessage(BaseModel):
    """Wire format sent as raw JSON over the WebRTC "control" DataChannel.

    NOT a ``SignalingMessage`` payload - like ``InputEvent``/``AuthMessage``,
    this never touches the signaling WebSocket. The host sends exactly one
    of these to the controller right before closing the connection via
    HostSession.stop_session() (project plan, stage 6A bugfix), so the
    controller can tell "the host intentionally ended this session" apart
    from "the connection just died" - the two need different reactions
    (don't auto-reconnect vs. do). Delivering this over the already-open
    DataChannel (rather than through the signaling server) means it still
    arrives even if the controller has lost its signaling connection, since
    the DataChannel is independent of it.
    """

    reason: Literal["stopped"]
