"""The GUI wiring must produce exactly one signaling connection (project
plan, stage 9З).

``HostSession``/``ControllerSession`` take ``hub`` as an *optional* argument so
the single-role entry points (app/host.py, app/controller.py) and the existing
tests keep working untouched. The cost of that convenience is that a future
edit could drop the argument on the GUI path and silently restore the defect:
two connections under one device_id, evicting each other on the server.

The structural half of the defence is that the GUI has nothing to build a
second hub out of - ``MainWindow`` passes ``host_session.hub`` to
``ConnectScreen``, which passes it to ``ReconnectingController``, none of which
sees a server URL any more. This is the executable half: it walks that exact
chain of objects and counts the connections that come out of it.

Deliberately not a Qt test - it exercises the wiring, not the widgets, so it
runs in the ordinary (non-integration) suite that ``release.ps1`` gates on.
"""

import asyncio
from pathlib import Path
from typing import Any, ClassVar

import pytest
from aiortc import RTCConfiguration
from conftest import make_identity
from protocol import IceServersPayload, MessageType

from app.trust import TrustStore
from app.webrtc import controller_session as controller_session_module
from app.webrtc import host_session as host_session_module
from app.webrtc import signaling_hub as hub_module
from app.webrtc.host_session import HostSession
from app.webrtc.reconnecting_controller import ReconnectingController

_DEVICE_ID = "gui-wiring-device"


class _CountingSignalingClient:
    created: ClassVar[list["_CountingSignalingClient"]] = []

    def __init__(self, server_url: str, device_id: str, *_args: Any, **_kwargs: Any) -> None:
        self.device_id = device_id
        self.handlers: dict[MessageType, Any] = {}
        self.on_disconnect: Any = None
        self.ice_servers_payload = IceServersPayload(servers=[])
        # No TTL (project plan, stage 9Н) - ensure_fresh_ice_servers() must
        # see this as "nothing to refresh" and stay a no-op.
        self.ice_credentials_expire_at: float | None = None
        _CountingSignalingClient.created.append(self)

    async def connect(self) -> None:
        return None

    def on(self, message_type: MessageType, handler: Any) -> None:
        self.handlers[message_type] = handler

    async def close(self) -> None:
        return None

    async def send_offer(self, target_id: str, sdp: str) -> None:
        return None


@pytest.fixture(autouse=True)
def _counting_signaling(monkeypatch: pytest.MonkeyPatch) -> None:
    _CountingSignalingClient.created.clear()
    monkeypatch.setattr(hub_module, "SignalingClient", _CountingSignalingClient)
    for module in (host_session_module, controller_session_module):
        monkeypatch.setattr(
            module, "build_rtc_configuration", lambda _payload: RTCConfiguration(iceServers=[])
        )


def test_the_gui_object_graph_opens_exactly_one_signaling_connection(tmp_path: Path) -> None:
    async def scenario() -> None:
        identity = make_identity(_DEVICE_ID)
        # app/gui/__main__.py builds the HostSession, which owns the hub.
        host = HostSession("ws://test", identity, TrustStore(tmp_path), password="gui-wiring")
        await host.start()

        # MainWindow._show_connect_screen -> ConnectScreen -> _connect():
        # the hub is taken from the host session, never rebuilt.
        wrapper = ReconnectingController(host.hub, identity, "some-remote-host", "gui-wiring")
        try:
            await wrapper.start()
        finally:
            await wrapper.close()
            await host.shutdown()

        assert len(_CountingSignalingClient.created) == 1, (
            f"the GUI path opened {len(_CountingSignalingClient.created)} signaling connections "
            "for one device_id - the server keeps one and evicts the rest"
        )

    asyncio.run(scenario())


def test_a_second_controller_attempt_still_reuses_the_one_connection(tmp_path: Path) -> None:
    """ReconnectingController builds a fresh ControllerSession per attempt
    (aiortc can't reuse a closed pc). Each attempt must borrow the same
    connection, not open its own - the reconnect path is where a per-session
    client would do the most damage, since it fires exactly when the network
    is already unhappy."""

    async def scenario() -> None:
        identity = make_identity(_DEVICE_ID)
        host = HostSession("ws://test", identity, TrustStore(tmp_path), password="gui-wiring")
        await host.start()
        wrapper = ReconnectingController(host.hub, identity, "some-remote-host", "gui-wiring")
        try:
            await wrapper.start()
            await wrapper._connect_once()  # what a reconnect attempt does
        finally:
            await wrapper.close()
            await host.shutdown()

        assert len(_CountingSignalingClient.created) == 1

    asyncio.run(scenario())
