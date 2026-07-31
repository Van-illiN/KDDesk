"""Async client for the KDDesk signaling server's ``/ws/{device_id}``."""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Literal
from urllib.parse import quote

import websockets
from protocol import (
    PUBLIC_KEY_FINGERPRINT_QUERY_PARAM,
    ConnectDeclinedPayload,
    ErrorPayload,
    IceCandidatePayload,
    IceServersPayload,
    MessageType,
    SDPPayload,
    SignalingMessage,
)
from pydantic import ValidationError

logger = logging.getLogger(__name__)

Handler = Callable[[SignalingMessage], Awaitable[None]]

# Every SignalingClient that has connected and not yet closed, keyed by
# device_id (project plan, stage 9З). The signaling server keeps exactly one
# connection per device_id and evicts the previous one on every new
# registration, so a process holding two of them under the same ID knocks
# itself offline in a loop - that was the 1.5.0 defect. SignalingHub is now the
# only thing that builds a client, which should make a second one impossible;
# this registry is the runtime alarm for the case where a future change
# reintroduces one anyway, since the symptom (a connection that silently stops
# receiving) is otherwise very hard to read from a log.
_live_clients: dict[str, list["SignalingClient"]] = {}


class RegistrationRejected(Exception):
    """Raised by :meth:`SignalingClient.connect` when the server refuses
    registration (project plan, stage 8А) - e.g. this device_id is already
    live under a different device's key. ``message`` is human-readable,
    meant to be shown to the user as-is (see the server's
    ``ConnectionManager``/``websocket_endpoint``)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class SignalingClient:
    """Thin async wrapper around the signaling server's WebSocket endpoint.

    Usage: register handlers with :meth:`on`, call :meth:`connect`, then use
    :meth:`send_offer`/:meth:`send_answer` to talk to a peer. Incoming
    messages are dispatched to handlers in the background (see
    ``client/app/webrtc/consumer.py`` for a similar background-task +
    callback pattern used elsewhere in this codebase).
    """

    def __init__(
        self,
        server_url: str,
        device_id: str,
        public_key_fingerprint: str | None = None,
        owner: str = "unknown",
    ) -> None:
        self._owner = owner
        self._url = f"{server_url.rstrip('/')}/ws/{device_id}"
        if public_key_fingerprint is not None:
            self._url += f"?{PUBLIC_KEY_FINGERPRINT_QUERY_PARAM}={quote(public_key_fingerprint)}"
        self._device_id = device_id
        self._connection: websockets.ClientConnection | None = None
        self._handlers: dict[MessageType, Handler] = {}
        self._listen_task: asyncio.Task[None] | None = None
        self._closing = False

        # Called when the connection drops unexpectedly (network issue, the
        # server restarting, ...) - NOT when :meth:`close` is called for a
        # deliberate, expected shutdown. See HostSession/ControllerSession
        # for how each side reacts (stage 6A, project plan).
        self.on_disconnect: Callable[[], None] | None = None

        # Set by connect() from the REGISTER ack's payload (project plan,
        # stage 7.0) - None if the server sent no payload at all (an older
        # server, from before this stage) or a malformed one. See
        # app/webrtc/ice_config.py for how this becomes an RTCConfiguration,
        # including the fallback for both of those cases.
        self.ice_servers_payload: IceServersPayload | None = None

    def on(self, message_type: MessageType, handler: Handler) -> None:
        """Register ``handler`` to be awaited for every incoming message of this type."""
        self._handlers[message_type] = handler

    async def connect(self) -> None:
        self._connection = await websockets.connect(self._url)
        # The server sends a REGISTER ack right after accepting the
        # connection; wait for it so callers know registration succeeded
        # before doing anything else.
        raw = await self._connection.recv()
        ack = SignalingMessage.model_validate_json(raw)
        if ack.type is MessageType.ERROR:
            # Registration was refused (project plan, stage 8А) - e.g. a
            # duplicate device_id under a different key. The server closes
            # the connection right after sending this, so there's nothing
            # further to do here but surface it as a specific exception
            # callers can catch and show to the user.
            payload = ErrorPayload.model_validate(ack.payload)
            raise RegistrationRejected(payload.message)
        if ack.type is not MessageType.REGISTER:
            raise RuntimeError(f"Expected a registration ack, got {ack.type!r} instead")
        if ack.payload is not None:
            try:
                self.ice_servers_payload = IceServersPayload.model_validate(ack.payload)
            except ValidationError:
                logger.warning("REGISTER ack had a malformed ICE servers payload, ignoring it.")
        logger.info(
            "Registered with signaling server as %s (owner=%s)", self._device_id, self._owner
        )
        self._register_as_live()
        self._listen_task = asyncio.create_task(self._listen())

    def _register_as_live(self) -> None:
        live = _live_clients.setdefault(self._device_id, [])
        live.append(self)
        if len(live) > 1:
            logger.error(
                "Two live signaling connections for device %s (owners: %s) - the server keeps "
                "only one and will evict the older; this process is about to knock itself "
                "offline. See SignalingHub (project plan, stage 9З).",
                self._device_id,
                ", ".join(client._owner for client in live),
            )

    def _forget_as_live(self) -> None:
        live = _live_clients.get(self._device_id)
        if live is None:
            return
        if self in live:
            live.remove(self)
        if not live:
            del _live_clients[self._device_id]

    async def _listen(self) -> None:
        assert self._connection is not None
        try:
            async for raw in self._connection:
                message = SignalingMessage.model_validate_json(raw)
                handler = self._handlers.get(message.type)
                if handler is not None:
                    await handler(message)
                else:
                    logger.debug("No handler registered for message type %s", message.type)
        except websockets.ConnectionClosed:
            logger.info("Signaling connection closed")
        except asyncio.CancelledError:
            # The listen task was cancelled (close() below, or the event loop
            # shutting down) - that's a deliberate stop, never a network
            # drop, so don't let the finally treat it as one and kick off a
            # reconnect. (close() also sets _closing, but a bare loop-shutdown
            # cancel does not - this makes both cases behave the same.)
            self._closing = True
            raise
        finally:
            self._forget_as_live()
            # Only fire for an *unexpected* drop - close() sets _closing
            # before cancelling this task, so a deliberate shutdown doesn't
            # also look like a disconnect to callers.
            if not self._closing and self.on_disconnect is not None:
                self.on_disconnect()

    async def _send(self, message: SignalingMessage) -> None:
        assert self._connection is not None, "call connect() first"
        await self._connection.send(message.model_dump_json())

    async def send_offer(self, target_id: str, sdp: str) -> None:
        await self._send(
            SignalingMessage(
                type=MessageType.OFFER,
                sender_id=self._device_id,
                target_id=target_id,
                payload=SDPPayload(sdp=sdp, type="offer").model_dump(),
            )
        )

    async def send_answer(self, target_id: str, sdp: str) -> None:
        await self._send(
            SignalingMessage(
                type=MessageType.ANSWER,
                sender_id=self._device_id,
                target_id=target_id,
                payload=SDPPayload(sdp=sdp, type="answer").model_dump(),
            )
        )

    async def send_ice_candidate(
        self,
        target_id: str,
        candidate: str,
        sdp_mid: str | None,
        sdp_mline_index: int | None,
    ) -> None:
        # TODO(mvp): not called anywhere in host.py/controller.py. Kept for
        # protocol completeness only - see IceCandidatePayload's docstring in
        # shared/protocol.py for why the installed aiortc version doesn't
        # need (or support) trickling individual ICE candidates.
        await self._send(
            SignalingMessage(
                type=MessageType.ICE_CANDIDATE,
                sender_id=self._device_id,
                target_id=target_id,
                payload=IceCandidatePayload(
                    candidate=candidate, sdp_mid=sdp_mid, sdp_mline_index=sdp_mline_index
                ).model_dump(),
            )
        )

    async def send_connect_pending(self, target_id: str) -> None:
        await self._send(
            SignalingMessage(
                type=MessageType.CONNECT_PENDING,
                sender_id=self._device_id,
                target_id=target_id,
            )
        )

    async def send_connect_declined(
        self, target_id: str, reason: Literal["declined", "timeout", "busy", "not_accepting"]
    ) -> None:
        await self._send(
            SignalingMessage(
                type=MessageType.CONNECT_DECLINED,
                sender_id=self._device_id,
                target_id=target_id,
                payload=ConnectDeclinedPayload(reason=reason).model_dump(),
            )
        )

    async def close(self) -> None:
        self._closing = True
        self._forget_as_live()
        logger.info("Closing signaling connection for %s (owner=%s)", self._device_id, self._owner)
        if self._listen_task is not None:
            self._listen_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._listen_task
        if self._connection is not None:
            await self._connection.close()
