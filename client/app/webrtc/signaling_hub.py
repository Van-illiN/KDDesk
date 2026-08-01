"""Owns the process's single signaling connection and fans incoming messages
out to whoever asked for them (project plan, stage 9З).

Why this exists
---------------
The signaling server keeps exactly one connection per ``device_id`` and closes
the previous one whenever a new registration arrives (see
``signaling-server/app/connection_manager.py``). Before this stage
``HostSession`` and ``ControllerSession`` each built their own
``SignalingClient`` under the same ``identity.device_id``, so hosting and
connecting out from the same machine made the two evict each other in a loop:
the host noticed its drop, reconnected, evicted the controller in turn, and the
ANSWER for the controller's offer landed on the host's socket - which has no
handler for one. The controller then waited forever. Eleven evictions in a day
across five devices; "Устройство занято другим подключением", "Host ... is not
reachable via the signaling server" and "only a full restart fixes it" were all
the same defect.

The rule this class exists to enforce: **one process, one signaling
connection.** ``SignalingClient`` is constructed here and nowhere else.

That same class of bug had already been patched once, locally, at stage 6A -
``app/gui/connect_screen.py`` closes the previous controller wrapper before
building a new one for exactly this reason. Curing one instance of it without
naming the general rule left the host↔controller pair broken.

Routing
-------
``OFFER`` belongs to the host; ``ANSWER``, ``PEER_UNAVAILABLE``,
``CONNECT_PENDING`` and ``CONNECT_DECLINED`` belong to the controller.

``ERROR`` is the only ambiguous one, since the server sends it to whoever
caused it. It goes to the controller if a controller subscription is active,
otherwise to the host: the common source by far is the rate limiter refusing an
OFFER, and the controller is the side that otherwise hangs on "Ждём ответа от
хоста..." forever, while the host's only reaction was ever to log it. Either
way the hub logs it in full, so which side received it never decides whether it
shows up in the log at all.

"Active" is not a judgement call: a subscription is active from
:meth:`subscribe` until :meth:`unsubscribe`, and ``unsubscribe`` is synchronous
and runs as the *first* statement of ``ControllerSession.stop()``, before any
await. There is therefore no window in which a session is stopping but its
subscription still counts.

Lifetime
--------
A ``ControllerSession`` starts and ends many times over one ``HostSession``'s
life, so subscriptions come and go while the connection stays up. At most one
subscription per role exists at a time: subscribing again for a role that
already has one expires the old one. That is what a controller reconnect
attempt does (``ReconnectingController._connect_once`` builds a new session
without stopping the old one), and it means a stale attempt can never keep
receiving.

Reconnection is the hub's job, not any session's - the exponential backoff loop
moved here wholesale from ``HostSession._reconnect_signaling``. Subscriptions
are told about both directions of the transition, :meth:`on_signaling_lost` and
:meth:`on_reconnected`; neither is inferred. After a reconnect every live
subscription's handlers are re-registered, which incidentally fixes an old bug:
the host's own reconnect used to re-register only ``OFFER``, silently dropping
its ``ERROR`` handler for the rest of the process's life.

``RegistrationRejected`` (stage 8А - this device_id is live under a different
key) is terminal and now process-wide: the hub stops retrying, tells every
subscription, and fails any later :meth:`ensure_connected` immediately rather
than appearing to work. An already-established P2P session is *not* torn down -
it does not depend on signaling - but nothing will be able to reconnect it once
it does drop.
"""

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from typing import Literal

from protocol import ErrorPayload, IceServersPayload, MessageType, SignalingMessage

from app.identity import DeviceIdentity
from app.webrtc.signaling import Handler, RegistrationRejected, SignalingClient

logger = logging.getLogger(__name__)

Role = Literal["host", "controller"]

# Copied from HostSession, where this loop used to live.
_RECONNECT_INITIAL_DELAY = 2.0
_RECONNECT_MAX_DELAY = 30.0

# Project plan, stage 9Н.
_ICE_REFRESH_FRACTION = 0.8  # re-request at 80% of the credentials' TTL
_ICE_REFRESH_RETRY_DELAY = 60.0  # after a failed background refresh
_ICE_REFRESH_MARGIN_SECONDS = 60.0  # session-start safety net: refresh this
# far ahead of expiry, not only once already expired - a session starting
# seconds before the deadline would otherwise gather ICE candidates with a
# credential that dies mid-gather.

_ROLE_FOR_TYPE: dict[MessageType, Role] = {
    MessageType.OFFER: "host",
    MessageType.ANSWER: "controller",
    MessageType.PEER_UNAVAILABLE: "controller",
    MessageType.CONNECT_PENDING: "controller",
    MessageType.CONNECT_DECLINED: "controller",
}


class SubscriptionExpired(RuntimeError):
    """Raised when a session tries to send through a subscription it no longer
    holds - it was stopped, or replaced by a newer attempt for the same role.

    This deliberately restores a safety net the shared connection took away.
    Each session used to own its socket, so a stale coroutine waking up after
    ``stop()`` and trying to send would fail on a closed connection. The socket
    is somebody else's now and stays open, so without this an offer from an
    abandoned attempt would go out for real - see the identity guards in
    ``ControllerSession.start()``, especially the one after ICE gathering.
    """


class SignalingSubscription:
    """One session's claim on the shared connection, for as long as it lasts.

    Sessions hold this instead of a ``SignalingClient`` and compare against it
    the way they used to compare against their own client
    (``if self._subscription is not subscription: return``) - the token changes
    per attempt even though the underlying connection does not.
    """

    def __init__(self, hub: "SignalingHub", role: Role, handlers: dict[MessageType, Handler]):
        self._hub = hub
        self.role = role
        self.handlers = handlers
        # Snapshot, not a live view: a pc is built once from this and cannot
        # survive an ICE reconfiguration anyway.
        self.ice_servers_payload: IceServersPayload | None = hub.ice_servers_payload

        self.on_signaling_lost: Callable[[], None] | None = None
        self.on_reconnected: Callable[[], None] | None = None
        self.on_registration_rejected: Callable[[str], None] | None = None

    @property
    def active(self) -> bool:
        return self._hub.is_active(self)

    def _require_active(self) -> SignalingClient:
        if not self.active:
            raise SubscriptionExpired(f"the {self.role} subscription is no longer current")
        client = self._hub.client
        if client is None:
            raise SubscriptionExpired("the signaling connection is not established")
        return client

    async def send_offer(self, target_id: str, sdp: str) -> None:
        await self._require_active().send_offer(target_id, sdp)

    async def send_answer(self, target_id: str, sdp: str) -> None:
        await self._require_active().send_answer(target_id, sdp)

    async def send_connect_pending(self, target_id: str) -> None:
        await self._require_active().send_connect_pending(target_id)

    async def send_connect_declined(
        self, target_id: str, reason: Literal["declined", "timeout", "busy", "not_accepting"]
    ) -> None:
        await self._require_active().send_connect_declined(target_id, reason)


class SignalingHub:
    """The one place a ``SignalingClient`` is created. See the module docstring."""

    def __init__(self, server: str, identity: DeviceIdentity) -> None:
        self.server = server
        self._identity = identity
        self.device_id = identity.device_id

        self._client: SignalingClient | None = None
        self._subscriptions: dict[Role, SignalingSubscription] = {}
        self._connect_lock = asyncio.Lock()
        self._reconnect_task: asyncio.Task[None] | None = None
        self._reconnecting = False
        self._closing = False
        # Terminal once set (stage 8А) - holds the server's own message.
        self._rejected: str | None = None
        self.ice_servers_payload: IceServersPayload | None = None
        # Background re-issuance timer (project plan, stage 9Н) - one per
        # process, like the connection itself, not one per host/controller
        # session; see the module docstring's "one process, one signaling
        # connection" rule.
        self._ice_refresh_task: asyncio.Task[None] | None = None

    # ---- connection ----------------------------------------------------

    @property
    def client(self) -> SignalingClient | None:
        return self._client

    async def ensure_connected(self) -> None:
        """Connect if not already connected. Idempotent and safe to call from
        several sessions concurrently - the lock is what makes "one process,
        one connection" hold even when the host is starting up at the same
        moment the user clicks "Подключиться"."""
        if self._rejected is not None:
            raise RegistrationRejected(self._rejected)
        async with self._connect_lock:
            if self._client is not None:
                return
            client = SignalingClient(
                self.server, self.device_id, self._identity.fingerprint(), owner="hub"
            )
            client.on_disconnect = self._on_disconnect
            try:
                await client.connect()
            except RegistrationRejected as exc:
                self._enter_rejected_state(exc.message)
                raise
            self._client = client
            self.ice_servers_payload = client.ice_servers_payload
            self._register_handlers()
            self._restart_ice_refresh_task()

    async def ensure_fresh_ice_servers(self, timeout: float = 3.0) -> None:
        """Session-start safety net (project plan, stage 9Н): if the cached
        ICE credentials are already within ``_ICE_REFRESH_MARGIN_SECONDS`` of
        expiring - e.g. a session starting after the process sat in the tray
        for over an hour, just ahead of the background timer's next tick -
        request a synchronous re-issuance with a short timeout. Never raises
        and never blocks longer than ``timeout``: stale credentials are
        strictly better than none, since STUN/direct P2P don't depend on them
        at all, so a signaling server that's briefly unreachable must not
        block or fail the session over this.
        """
        client = self._client
        if client is None or client.ice_credentials_expire_at is None:
            return
        if client.ice_credentials_expire_at - time.monotonic() >= _ICE_REFRESH_MARGIN_SECONDS:
            return
        if await client.request_ice_refresh(timeout=timeout):
            self.ice_servers_payload = client.ice_servers_payload

    def _restart_ice_refresh_task(self) -> None:
        if self._ice_refresh_task is not None and not self._ice_refresh_task.done():
            self._ice_refresh_task.cancel()
        client = self._client
        if client is None or client.ice_credentials_expire_at is None:
            # No TTL - an older server, or TURN isn't configured. Don't
            # invent one; just don't run the timer at all (project plan,
            # stage 9Н).
            self._ice_refresh_task = None
            return
        self._ice_refresh_task = asyncio.ensure_future(self._ice_refresh_loop())

    async def _ice_refresh_loop(self) -> None:
        """Background timer (project plan, stage 9Н): re-requests TURN
        credentials at 80% of their TTL, for as long as the connection stays
        up. One timer per process regardless of how many sessions (host,
        controller) are attached, mirroring "one process, one signaling
        connection" for ICE credential refresh.
        """
        while True:
            client = self._client
            if client is None or client.ice_servers_payload is None:
                return
            ttl_seconds = client.ice_servers_payload.ttl_seconds
            if ttl_seconds is None:
                return
            await asyncio.sleep(ttl_seconds * _ICE_REFRESH_FRACTION)
            client = self._client
            if client is None:
                return
            if await client.request_ice_refresh(timeout=10.0):
                self.ice_servers_payload = client.ice_servers_payload
                logger.info("Refreshed ICE credentials in the background.")
                continue
            logger.warning(
                "Background ICE credential refresh failed; retrying in %ss.",
                _ICE_REFRESH_RETRY_DELAY,
            )
            await asyncio.sleep(_ICE_REFRESH_RETRY_DELAY)

    def _register_handlers(self) -> None:
        """Point every routable message type at :meth:`_dispatch`.

        Registering the hub's own dispatcher rather than the sessions'
        handlers is what makes a reconnect safe: the set of types the
        connection listens for never depends on which sessions happened to be
        alive when it was established.
        """
        assert self._client is not None
        for message_type in (*_ROLE_FOR_TYPE, MessageType.ERROR):
            self._client.on(message_type, self._dispatch)

    async def _dispatch(self, message: SignalingMessage) -> None:
        if message.type is MessageType.ERROR:
            await self._dispatch_error(message)
            return
        role = _ROLE_FOR_TYPE.get(message.type)
        subscription = self._subscriptions.get(role) if role is not None else None
        handler = subscription.handlers.get(message.type) if subscription is not None else None
        if handler is None:
            logger.warning(
                "Dropping %s: no %s session is listening right now",
                message.type.value,
                role or "known",
            )
            return
        await handler(message)

    async def _dispatch_error(self, message: SignalingMessage) -> None:
        payload = ErrorPayload.model_validate(message.payload)
        # A controller is the usual cause (the rate limiter refusing its
        # OFFER) and the only side that hangs without being told; the host
        # only ever logged these. Logged here regardless of recipient so the
        # record never depends on who happened to be listening.
        subscription = self._subscriptions.get("controller") or self._subscriptions.get("host")
        logger.warning(
            "Signaling server reported an error: %s (delivered to %s)",
            payload.message,
            subscription.role if subscription is not None else "nobody",
        )
        if subscription is None:
            return
        handler = subscription.handlers.get(MessageType.ERROR)
        if handler is not None:
            await handler(message)

    # ---- subscriptions -------------------------------------------------

    def subscribe(self, role: Role, handlers: dict[MessageType, Handler]) -> SignalingSubscription:
        """Claim the connection for ``role``, expiring any previous claim.

        Replacing rather than rejecting is deliberate:
        ``ReconnectingController`` builds its next ``ControllerSession``
        without stopping the previous one, so without this a failed attempt
        would keep its subscription forever and keep receiving messages meant
        for its successor.
        """
        previous = self._subscriptions.get(role)
        if previous is not None:
            logger.info("Replacing the active %s signaling subscription", role)
        subscription = SignalingSubscription(self, role, handlers)
        self._subscriptions[role] = subscription
        return subscription

    def unsubscribe(self, subscription: SignalingSubscription) -> None:
        """Release ``subscription``'s claim - synchronous by contract.

        Callers must run this before their first await when stopping, so that
        "is this subscription active" never has an ambiguous answer (the ERROR
        routing rule depends on it). The identity check makes a late
        unsubscribe from an attempt that was already replaced a no-op, rather
        than letting it evict its own successor - the same last-writer-wins
        hazard the server's ``ConnectionManager.unregister`` guards against.
        """
        if self._subscriptions.get(subscription.role) is not subscription:
            return
        del self._subscriptions[subscription.role]

    def is_active(self, subscription: SignalingSubscription) -> bool:
        return self._subscriptions.get(subscription.role) is subscription

    # ---- loss and recovery ---------------------------------------------

    def _on_disconnect(self) -> None:
        if self._closing or self._rejected is not None or self._reconnecting:
            return
        self._reconnecting = True
        self._client = None
        if self._ice_refresh_task is not None:
            self._ice_refresh_task.cancel()
            self._ice_refresh_task = None
        for subscription in list(self._subscriptions.values()):
            if subscription.on_signaling_lost is not None:
                subscription.on_signaling_lost()

        # Checked *after* notifying, because being told is what makes a dead
        # controller attempt release its subscription. A hub nobody is
        # subscribed to must not reconnect: it would re-register this
        # device_id purely to sit idle, and - since the server allows one
        # connection per device_id - evict whoever legitimately holds it now.
        # That is the 1.5.0 defect one level up, and a hub for a finished
        # controller attempt is exactly the case. Nothing is lost by
        # stopping: the next ensure_connected() reconnects on demand.
        if not self._subscriptions:
            self._reconnecting = False
            logger.info("Signaling connection lost with no sessions attached - not reconnecting.")
            return
        logger.warning("Signaling connection lost - reconnecting in the background.")
        self._reconnect_task = asyncio.ensure_future(self._reconnect())

    async def _reconnect(self) -> None:
        delay = _RECONNECT_INITIAL_DELAY
        while not self._closing:
            await asyncio.sleep(delay)
            if self._closing:
                return
            client = SignalingClient(
                self.server, self.device_id, self._identity.fingerprint(), owner="hub"
            )
            client.on_disconnect = self._on_disconnect
            try:
                await client.connect()
            except OSError:
                # Server still unreachable - keep trying, no attempt limit
                # (project plan, stage 6A) but cap the delay.
                # TODO(mvp): a permanently wrong --server URL loops here
                # forever too - telling "misconfigured" apart from
                # "temporarily down" is out of scope for this MVP policy.
                delay = min(delay * 2, _RECONNECT_MAX_DELAY)
                continue
            except RegistrationRejected as exc:
                self._enter_rejected_state(exc.message)
                return

            self._client = client
            self.ice_servers_payload = client.ice_servers_payload
            self._register_handlers()
            self._restart_ice_refresh_task()
            self._reconnecting = False
            logger.info("Reconnected to the signaling server.")
            for subscription in list(self._subscriptions.values()):
                if subscription.on_reconnected is not None:
                    subscription.on_reconnected()
            return

    def _enter_rejected_state(self, message: str) -> None:
        self._rejected = message
        self._reconnecting = False
        self._client = None
        if self._ice_refresh_task is not None:
            self._ice_refresh_task.cancel()
            self._ice_refresh_task = None
        logger.error("Signaling registration rejected, giving up: %s", message)
        for subscription in list(self._subscriptions.values()):
            if subscription.on_registration_rejected is not None:
                subscription.on_registration_rejected(message)

    # ---- shutdown ------------------------------------------------------

    async def close(self) -> None:
        self._closing = True
        if self._reconnect_task is not None and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reconnect_task
        if self._ice_refresh_task is not None and not self._ice_refresh_task.done():
            self._ice_refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._ice_refresh_task
        self._subscriptions.clear()
        if self._client is not None:
            await self._client.close()
            self._client = None
