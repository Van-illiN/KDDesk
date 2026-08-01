"""Unit tests for SignalingHub (project plan, stage 9З) - the object that
makes "one process, one signaling connection" true.

No network and no pytest-asyncio (matching the rest of client/tests): a fake
stands in for SignalingClient and each async scenario runs via asyncio.run().
"""

import asyncio
import logging
from typing import Any, ClassVar

import pytest
from conftest import make_identity
from protocol import IceServersPayload, MessageType, SignalingMessage

from app.webrtc import signaling_hub as hub_module
from app.webrtc.signaling import RegistrationRejected
from app.webrtc.signaling_hub import SignalingHub, SubscriptionExpired

_DEVICE_ID = "hub-test-device"


class _FakeClient:
    created: ClassVar[list["_FakeClient"]] = []
    fail_next_connect_with: ClassVar[Exception | None] = None
    # Project plan, stage 9Н: what request_ice_refresh() should simulate
    # returning next. None means "fails" (server unreachable/rate-limited);
    # an IceServersPayload means "succeeds with this payload".
    refresh_result: ClassVar[IceServersPayload | None] = None

    def __init__(self, server_url: str, device_id: str, *_args: Any, **_kwargs: Any) -> None:
        self.device_id = device_id
        self.handlers: dict[MessageType, Any] = {}
        self.sent: list[tuple[str, str]] = []
        self.on_disconnect: Any = None
        self.closed = False
        self.ice_servers_payload = IceServersPayload(servers=[])
        self.ice_credentials_expire_at: float | None = None
        self.refresh_calls = 0
        _FakeClient.created.append(self)

    async def connect(self) -> None:
        failure = _FakeClient.fail_next_connect_with
        if failure is not None:
            _FakeClient.fail_next_connect_with = None
            raise failure

    def on(self, message_type: MessageType, handler: Any) -> None:
        self.handlers[message_type] = handler

    async def close(self) -> None:
        self.closed = True

    async def send_offer(self, target_id: str, sdp: str) -> None:
        self.sent.append((target_id, sdp))

    async def request_ice_refresh(self, timeout: float = 3.0) -> bool:
        self.refresh_calls += 1
        if _FakeClient.refresh_result is None:
            return False
        self.ice_servers_payload = _FakeClient.refresh_result
        return True

    def drop(self) -> None:
        """Simulate an unexpected disconnect, the way SignalingClient._listen
        does from its finally block."""
        if self.on_disconnect is not None:
            self.on_disconnect()


@pytest.fixture(autouse=True)
def _fake_client(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeClient.created.clear()
    _FakeClient.fail_next_connect_with = None
    _FakeClient.refresh_result = None
    monkeypatch.setattr(hub_module, "SignalingClient", _FakeClient)
    monkeypatch.setattr(hub_module, "_RECONNECT_INITIAL_DELAY", 0.0)


def _hub() -> SignalingHub:
    return SignalingHub("ws://test", make_identity(_DEVICE_ID))


def _message(message_type: MessageType, text: str = "boom") -> SignalingMessage:
    payload = {"message": text} if message_type is MessageType.ERROR else None
    return SignalingMessage(
        type=message_type, sender_id="peer", target_id=_DEVICE_ID, payload=payload
    )


def _recorder(seen: list[str], label: str) -> Any:
    async def handler(_message: SignalingMessage) -> None:
        seen.append(label)

    return handler


def test_ensure_connected_is_idempotent() -> None:
    async def scenario() -> None:
        hub = _hub()
        await hub.ensure_connected()
        await hub.ensure_connected()
        await hub.ensure_connected()
        assert len(_FakeClient.created) == 1

    asyncio.run(scenario())


def test_messages_go_to_the_role_that_owns_them() -> None:
    async def scenario() -> None:
        hub = _hub()
        seen: list[str] = []
        hub.subscribe("host", {MessageType.OFFER: _recorder(seen, "host-offer")})
        hub.subscribe("controller", {MessageType.ANSWER: _recorder(seen, "controller-answer")})
        await hub.ensure_connected()

        dispatch = _FakeClient.created[0].handlers[MessageType.OFFER]
        await dispatch(_message(MessageType.OFFER))
        await dispatch(_message(MessageType.ANSWER))

        assert seen == ["host-offer", "controller-answer"]

    asyncio.run(scenario())


def test_error_goes_to_the_controller_while_one_is_active() -> None:
    async def scenario() -> None:
        hub = _hub()
        seen: list[str] = []
        hub.subscribe("host", {MessageType.ERROR: _recorder(seen, "host")})
        controller = hub.subscribe("controller", {MessageType.ERROR: _recorder(seen, "controller")})
        await hub.ensure_connected()
        dispatch = _FakeClient.created[0].handlers[MessageType.ERROR]

        await dispatch(_message(MessageType.ERROR))
        assert seen == ["controller"]

        # ... and back to the host once the controller attempt is over.
        hub.unsubscribe(controller)
        await dispatch(_message(MessageType.ERROR))
        assert seen == ["controller", "host"]

    asyncio.run(scenario())


def test_error_is_logged_whichever_side_receives_it(caplog: pytest.LogCaptureFixture) -> None:
    """Diagnostics must not depend on who happened to be listening - the host
    used to be the only side that logged these."""

    async def scenario() -> None:
        hub = _hub()
        hub.subscribe("controller", {MessageType.ERROR: _recorder([], "controller")})
        await hub.ensure_connected()
        dispatch = _FakeClient.created[0].handlers[MessageType.ERROR]
        with caplog.at_level(logging.WARNING, logger="app.webrtc.signaling_hub"):
            await dispatch(_message(MessageType.ERROR, "rate limited"))

    asyncio.run(scenario())
    assert any("rate limited" in record.getMessage() for record in caplog.records)


def test_subscribing_again_for_a_role_expires_the_previous_subscription() -> None:
    """ReconnectingController builds its next attempt without stopping the
    previous one - the old attempt must stop being able to send or receive."""

    async def scenario() -> None:
        hub = _hub()
        await hub.ensure_connected()
        first = hub.subscribe("controller", {})
        second = hub.subscribe("controller", {})

        assert not first.active
        assert second.active
        with pytest.raises(SubscriptionExpired):
            await first.send_offer("target", "sdp")
        await second.send_offer("target", "sdp")
        assert _FakeClient.created[0].sent == [("target", "sdp")]

    asyncio.run(scenario())


def test_a_late_unsubscribe_does_not_evict_its_successor() -> None:
    """Same last-writer-wins hazard the server's unregister() guards against:
    a stale attempt tearing down after it was already replaced must be a
    no-op, not a removal of whoever replaced it."""

    async def scenario() -> None:
        hub = _hub()
        first = hub.subscribe("controller", {})
        second = hub.subscribe("controller", {})
        hub.unsubscribe(first)  # the replaced attempt's late teardown
        assert second.active

    asyncio.run(scenario())


def test_reconnect_reregisters_every_live_subscription() -> None:
    """The host's own reconnect loop used to re-register only OFFER, quietly
    dropping its ERROR handler for the rest of the process's life. Handlers
    now belong to the hub, so a reconnect cannot lose any of them."""

    async def scenario() -> None:
        hub = _hub()
        seen: list[str] = []
        hub.subscribe("host", {MessageType.OFFER: _recorder(seen, "host-offer")})
        hub.subscribe("controller", {MessageType.ANSWER: _recorder(seen, "controller-answer")})
        await hub.ensure_connected()

        lost: list[str] = []
        reconnected: list[str] = []
        for role in ("host", "controller"):
            subscription = hub._subscriptions[role]  # type: ignore[index]
            subscription.on_signaling_lost = lambda role=role: lost.append(role)  # type: ignore[misc]
            subscription.on_reconnected = lambda role=role: reconnected.append(role)  # type: ignore[misc]

        _FakeClient.created[0].drop()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert sorted(lost) == ["controller", "host"]
        assert sorted(reconnected) == ["controller", "host"]
        assert len(_FakeClient.created) == 2

        dispatch = _FakeClient.created[1].handlers[MessageType.ANSWER]
        await dispatch(_message(MessageType.ANSWER))
        await dispatch(_message(MessageType.OFFER))
        assert seen == ["controller-answer", "host-offer"]

    asyncio.run(scenario())


def test_a_hub_with_no_subscriptions_does_not_reconnect() -> None:
    """Regression guard for a bug introduced *by* this stage's refactor.

    Moving reconnection from HostSession into the hub gave every hub a
    reconnect loop - including the private one a finished ControllerSession
    leaves behind. That hub would re-register the device_id purely to sit
    idle and, since the server allows one connection per device_id, evict
    whoever legitimately held it by then: the 1.5.0 defect one level up.
    A hub nobody is subscribed to must simply stop; the next
    ensure_connected() brings it back on demand.
    """

    async def scenario() -> None:
        hub = _hub()
        subscription = hub.subscribe("controller", {})
        await hub.ensure_connected()

        hub.unsubscribe(subscription)
        _FakeClient.created[0].drop()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        assert len(_FakeClient.created) == 1, "an unused hub grabbed the device_id back"

        # ... and it is not wedged: a new attempt reconnects on demand.
        hub.subscribe("controller", {})
        await hub.ensure_connected()
        assert len(_FakeClient.created) == 2

    asyncio.run(scenario())


def test_a_dead_controller_attempt_releases_its_subscription() -> None:
    """The other half of the guard above: the hub only learns it is unneeded
    because a lost, unverified attempt gives its subscription up rather than
    holding it until stop()."""
    from app.webrtc.controller_session import ControllerSession

    async def scenario() -> None:
        identity = make_identity(_DEVICE_ID)
        hub = SignalingHub("ws://test", identity)
        session = ControllerSession("ws://test", identity, "target", None, hub=hub)
        subscription = hub.subscribe("controller", {})
        session._subscription = subscription

        session._on_signaling_lost()

        assert not subscription.active

    asyncio.run(scenario())


def test_registration_rejected_is_terminal_and_tells_everyone() -> None:
    async def scenario() -> None:
        hub = _hub()
        rejected: list[str] = []
        subscription = hub.subscribe("host", {})
        subscription.on_registration_rejected = rejected.append

        _FakeClient.fail_next_connect_with = RegistrationRejected("ID занят")
        with pytest.raises(RegistrationRejected):
            await hub.ensure_connected()

        assert rejected == ["ID занят"]
        # Terminal: a later attempt fails immediately instead of looking like
        # it might work, and never opens another connection.
        with pytest.raises(RegistrationRejected):
            await hub.ensure_connected()
        assert len(_FakeClient.created) == 1

    asyncio.run(scenario())


def test_close_shuts_the_connection_and_drops_every_subscription() -> None:
    async def scenario() -> None:
        hub = _hub()
        subscription = hub.subscribe("host", {})
        await hub.ensure_connected()
        await hub.close()

        assert _FakeClient.created[0].closed
        assert not subscription.active

    asyncio.run(scenario())


# ---- ICE credential re-issuance (project plan, stage 9Н) -------------------


def test_no_ice_refresh_task_when_the_server_sends_no_ttl() -> None:
    """An older server (or TURN not configured) never sends ttl_seconds - the
    background timer must not run at all, not fall back to a made-up TTL."""

    async def scenario() -> None:
        hub = _hub()
        await hub.ensure_connected()
        assert hub._ice_refresh_task is None

    asyncio.run(scenario())


def test_ice_refresh_task_runs_at_80_percent_of_ttl() -> None:
    async def scenario() -> None:
        hub = _hub()
        await hub.ensure_connected()
        client = _FakeClient.created[0]
        client.ice_servers_payload = IceServersPayload(servers=[], ttl_seconds=1)
        client.ice_credentials_expire_at = asyncio.get_event_loop().time() + 1
        hub._restart_ice_refresh_task()

        await asyncio.sleep(0.5)
        assert client.refresh_calls == 0, "refreshed before 80% of the TTL elapsed"

        await asyncio.sleep(0.6)
        assert client.refresh_calls >= 1, "never refreshed by 80% of the TTL"

        await hub.close()

    asyncio.run(scenario())


def test_close_cancels_the_ice_refresh_task() -> None:
    async def scenario() -> None:
        hub = _hub()
        await hub.ensure_connected()
        client = _FakeClient.created[0]
        client.ice_servers_payload = IceServersPayload(servers=[], ttl_seconds=3600)
        client.ice_credentials_expire_at = asyncio.get_event_loop().time() + 3600
        hub._restart_ice_refresh_task()
        task = hub._ice_refresh_task
        assert task is not None and not task.done()

        await hub.close()

        assert task.done()

    asyncio.run(scenario())


def test_ensure_fresh_ice_servers_is_a_noop_when_credentials_are_still_fresh() -> None:
    async def scenario() -> None:
        hub = _hub()
        await hub.ensure_connected()
        client = _FakeClient.created[0]
        client.ice_credentials_expire_at = asyncio.get_event_loop().time() + 3600

        await hub.ensure_fresh_ice_servers()

        assert client.refresh_calls == 0

    asyncio.run(scenario())


def test_ensure_fresh_ice_servers_refreshes_within_the_margin() -> None:
    """Not just "already expired" - a session starting a few seconds before
    the deadline must not gather ICE candidates against a credential that
    dies mid-gather (see _ICE_REFRESH_MARGIN_SECONDS)."""

    async def scenario() -> None:
        hub = _hub()
        await hub.ensure_connected()
        client = _FakeClient.created[0]
        client.ice_credentials_expire_at = asyncio.get_event_loop().time() + 30.0
        fresh = IceServersPayload(servers=[], ttl_seconds=3600)
        _FakeClient.refresh_result = fresh

        await hub.ensure_fresh_ice_servers()

        assert client.refresh_calls == 1
        assert hub.ice_servers_payload is fresh

    asyncio.run(scenario())


def test_ensure_fresh_ice_servers_keeps_stale_credentials_on_failure() -> None:
    """Stale credentials are still better than none - STUN/direct P2P don't
    depend on them at all, so a failed refresh must not clear anything."""

    async def scenario() -> None:
        hub = _hub()
        await hub.ensure_connected()
        client = _FakeClient.created[0]
        client.ice_credentials_expire_at = asyncio.get_event_loop().time() - 5.0
        original = client.ice_servers_payload
        _FakeClient.refresh_result = None  # simulates a failed refresh

        await hub.ensure_fresh_ice_servers()

        assert client.refresh_calls == 1
        assert hub.ice_servers_payload is original

    asyncio.run(scenario())
