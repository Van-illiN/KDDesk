"""One process must hold exactly one signaling connection (project plan,
stage 9З).

This is the regression test for the defect that motivated 1.5.0: HostSession
and ControllerSession each built their own ``SignalingClient`` under the same
``identity.device_id``, while the signaling server keeps exactly one connection
per device_id and evicts the previous one on every new registration. Hosting
and connecting out from the same machine therefore knocked each other offline
in a loop, and the ANSWER ended up on the host's socket, which has no idea what
to do with one - the controller waited forever.

Deliberately a *unit* test, not an integration one. ``release.ps1``'s gate runs
``uv run pytest -q``, and ``addopts = "-m 'not integration'"`` deselects
integration tests - a marked test would have guarded this invariant only on the
runs where someone remembered to ask for it by hand. The end-to-end version
lives in test_host_and_controller_share_signaling.py.

``_FakeSignalingClient`` below models the one thing about the real server that
makes the defect possible: one live connection per device_id, and registering a
new one evicts the old (see signaling-server/app/connection_manager.py's
``register``). Both assertions are phrased against the invariant rather than
against any particular API, so they survive the refactor unchanged.
"""

import asyncio
from pathlib import Path
from typing import Any, ClassVar

import pytest
from aiortc import RTCConfiguration
from conftest import make_identity
from protocol import IceServersPayload, MessageType, SignalingMessage

from app.trust import TrustStore
from app.webrtc import controller_session as controller_session_module
from app.webrtc import host_session as host_session_module
from app.webrtc import signaling_hub as hub_module
from app.webrtc.controller_session import ControllerSession
from app.webrtc.host_session import HostSession
from app.webrtc.signaling_hub import SignalingHub

_PASSWORD = "shared-signaling-test"
_DEVICE_ID = "shared-signaling-device"


class _FakeSignalingClient:
    """Stands in for SignalingClient, modelling the server's one-connection-
    per-device_id rule so a second client under the same ID evicts the first
    exactly as ``ConnectionManager.register`` would."""

    live: ClassVar[dict[str, "_FakeSignalingClient"]] = {}
    created: ClassVar[list["_FakeSignalingClient"]] = []
    unhandled: ClassVar[list[MessageType]] = []

    def __init__(
        self,
        server_url: str,
        device_id: str,
        public_key_fingerprint: str | None = None,
        **_kwargs: Any,
    ) -> None:
        self.device_id = device_id
        self.handlers: dict[MessageType, Any] = {}
        self.sent: list[SignalingMessage] = []
        self.closed = False
        self.on_disconnect: Any = None
        # An empty list would make build_rtc_configuration fall back to
        # Google's STUN server, which a unit test must never reach out to.
        self.ice_servers_payload = IceServersPayload(servers=[])
        # No TTL (project plan, stage 9Н) - ensure_fresh_ice_servers() must
        # see this as "nothing to refresh" and stay a no-op.
        self.ice_credentials_expire_at: float | None = None
        _FakeSignalingClient.created.append(self)

    async def connect(self) -> None:
        evicted = _FakeSignalingClient.live.get(self.device_id)
        _FakeSignalingClient.live[self.device_id] = self
        if evicted is not None and evicted is not self:
            evicted.closed = True
            if evicted.on_disconnect is not None:
                evicted.on_disconnect()

    def on(self, message_type: MessageType, handler: Any) -> None:
        self.handlers[message_type] = handler

    async def close(self) -> None:
        self.closed = True
        if _FakeSignalingClient.live.get(self.device_id) is self:
            del _FakeSignalingClient.live[self.device_id]

    async def _send(self, message: SignalingMessage) -> None:
        self.sent.append(message)

    async def send_offer(self, target_id: str, sdp: str) -> None:
        await self._send(
            SignalingMessage(type=MessageType.OFFER, sender_id=self.device_id, target_id=target_id)
        )

    async def send_answer(self, target_id: str, sdp: str) -> None:
        await self._send(
            SignalingMessage(type=MessageType.ANSWER, sender_id=self.device_id, target_id=target_id)
        )

    async def send_connect_pending(self, target_id: str) -> None:
        await self._send(
            SignalingMessage(
                type=MessageType.CONNECT_PENDING, sender_id=self.device_id, target_id=target_id
            )
        )

    async def send_connect_declined(self, target_id: str, reason: str) -> None:
        await self._send(
            SignalingMessage(
                type=MessageType.CONNECT_DECLINED, sender_id=self.device_id, target_id=target_id
            )
        )


@pytest.fixture(autouse=True)
def _fake_signaling(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeSignalingClient.live.clear()
    _FakeSignalingClient.created.clear()
    _FakeSignalingClient.unhandled.clear()
    # Patched in signaling_hub, and only there: since stage 9З that module is
    # the one place a SignalingClient is constructed, which is the invariant
    # this file exists to hold. If a future change reintroduces one somewhere
    # else, this patch stops covering it and the counting assertion below
    # fails - the test notices the regression rather than papering over it.
    monkeypatch.setattr(hub_module, "SignalingClient", _FakeSignalingClient)
    for module in (host_session_module, controller_session_module):
        # No ICE servers at all: host candidates only, so gathering finishes
        # immediately and nothing in this test touches the network.
        monkeypatch.setattr(
            module, "build_rtc_configuration", lambda _payload: RTCConfiguration(iceServers=[])
        )
    # Reconnect delay: what used to turn an eviction into the observed
    # ping-pong. Keep the behaviour, drop the wall-clock wait.
    monkeypatch.setattr(hub_module, "_RECONNECT_INITIAL_DELAY", 0.0)


def _live_client() -> _FakeSignalingClient:
    """The one connection the server would consider registered right now."""
    client = _FakeSignalingClient.live.get(_DEVICE_ID)
    assert client is not None, "no signaling connection is registered at all"
    return client


def test_host_and_controller_share_one_signaling_client(tmp_path: Path) -> None:
    """The invariant itself: hosting and connecting out from the same process
    must not open a second socket under the same device_id."""

    async def scenario() -> None:
        identity = make_identity(_DEVICE_ID)
        hub = SignalingHub("ws://test", identity)
        host = HostSession("ws://test", identity, TrustStore(tmp_path), password=_PASSWORD, hub=hub)
        controller = ControllerSession(
            "ws://test", identity, "some-remote-host", _PASSWORD, hub=hub
        )
        try:
            await host.start()
            await controller.start()
            # Let any reconnect the eviction kicked off actually run.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        finally:
            await controller.stop()
            await host.shutdown()

        assert len(_FakeSignalingClient.created) == 1, (
            f"{len(_FakeSignalingClient.created)} SignalingClients created for one process - "
            "the host and the controller are evicting each other on the server"
        )

    asyncio.run(scenario())


def test_the_live_connection_can_handle_both_an_offer_and_an_answer(tmp_path: Path) -> None:
    """The consequence that actually broke connecting out: whichever socket the
    server ends up delivering to must know what to do with an ANSWER (the
    controller's business) *and* with an OFFER (the host's).

    Before the fix the host's reconnect won the race, so the surviving socket
    carried only the host's OFFER handler and an arriving ANSWER was dropped
    with "no handler registered" at debug level - the controller sat on
    "Ждём ответа от хоста..." forever.
    """

    async def scenario() -> None:
        identity = make_identity(_DEVICE_ID)
        hub = SignalingHub("ws://test", identity)
        host = HostSession("ws://test", identity, TrustStore(tmp_path), password=_PASSWORD, hub=hub)
        controller = ControllerSession(
            "ws://test", identity, "some-remote-host", _PASSWORD, hub=hub
        )
        try:
            await host.start()
            await controller.start()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            live = _live_client()
            assert MessageType.ANSWER in live.handlers, (
                "the registered connection cannot handle an ANSWER - "
                "the controller would wait forever"
            )
            assert MessageType.OFFER in live.handlers, (
                "the registered connection cannot handle an OFFER - "
                "the host has gone deaf to incoming connections"
            )
        finally:
            await controller.stop()
            await host.shutdown()

    asyncio.run(scenario())
