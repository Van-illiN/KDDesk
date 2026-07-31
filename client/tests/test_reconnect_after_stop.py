"""Integration test (project plan, stage 6A): after HostSession.stop_session()
("Остановить" in the GUI), a brand new controller connection must reach
"connected" (E2EE-verified) again - this was a known-untested area left over
from stage 4.

Marked ``integration`` and excluded from the default test run (see
``addopts`` in pyproject.toml) - it spawns a real signaling-server process
and drives real WebRTC negotiation end to end, which is much slower and
more environment-dependent than the rest of the suite (this repo's own
history has several notes about cold aiortc/uv startup taking anywhere from
under a second to 20+ seconds depending on machine load).

Run it explicitly with:
    uv run pytest tests/test_reconnect_after_stop.py -m integration --override-ini=addopts=
"""

import asyncio
from pathlib import Path

import pytest
from conftest import make_identity

from app.identity import DeviceIdentity
from app.trust import TrustStore
from app.webrtc.controller_session import ControllerSession
from app.webrtc.host_session import HostSession
from app.webrtc.reconnecting_controller import ReconnectingController
from app.webrtc.signaling_hub import SignalingHub

pytestmark = pytest.mark.integration

# signaling_server_url fixture lives in conftest.py (project plan, stage
# 7.1 - shared with test_concurrent_connect_stop.py).
_CONNECT_TIMEOUT = 30.0  # generous - cold aiortc startup can be slow
_PASSWORD = "reconnect-test-password"


async def _connect_and_wait_for_verified(
    url: str, controller_identity: DeviceIdentity, target_id: str
) -> ControllerSession:
    controller = ControllerSession(url, controller_identity, target_id, _PASSWORD)
    verified: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    def on_status_change(status: str, message: str) -> None:
        if verified.done():
            return
        if status == "connected":
            verified.set_result(None)
        elif status == "failed":
            verified.set_exception(AssertionError(f"controller reported failure: {message}"))

    controller.on_status_change = on_status_change
    await controller.start()
    await asyncio.wait_for(verified, timeout=_CONNECT_TIMEOUT)
    return controller


async def _run_reconnect_scenario(url: str, tmp_path: Path) -> None:
    host = HostSession(
        url, make_identity("reconnect-test-host"), TrustStore(tmp_path / "host"), _PASSWORD
    )
    host.require_confirmation = False  # no GUI here to answer the popup
    host_statuses: list[tuple[str, str | None]] = []
    # Host and controller each run their own independent _run_auth() task -
    # nothing guarantees the host's verification lands before the
    # controller's does, so wait for the host's own "connected" status via
    # a future registered *before* connecting, rather than assuming
    # ordering (a plain list-membership check right after the controller
    # resolves is a race, not a real synchronization point).
    host_connected: dict[str, asyncio.Future[None]] = {}

    def on_host_status_change(status: str, detail: str | None) -> None:
        host_statuses.append((status, detail))
        if status == "connected" and detail is not None:
            future = host_connected.get(detail)
            if future is not None and not future.done():
                future.set_result(None)

    host.on_status_change = on_host_status_change
    await host.start()

    async def connect_and_confirm_host(controller_device_id: str) -> ControllerSession:
        host_future: asyncio.Future[None] = asyncio.get_event_loop().create_future()
        host_connected[controller_device_id] = host_future
        controller = await _connect_and_wait_for_verified(
            url, make_identity(controller_device_id), host.device_id
        )
        await asyncio.wait_for(host_future, timeout=_CONNECT_TIMEOUT)
        return controller

    controller1 = await connect_and_confirm_host("reconnect-test-ctrl-1")
    try:
        await host.stop_session()
        await asyncio.sleep(0.5)  # let capture-backend teardown settle
    finally:
        await controller1.stop()

    controller2 = await connect_and_confirm_host("reconnect-test-ctrl-2")
    try:
        # Regression check for the stale-event race fixed alongside this
        # test: pyee schedules the pc's "connectionstatechange" handler as a
        # background task rather than awaiting it inline, so the *first*
        # pc's delayed "closed" event could arrive after the *second*
        # connection is already established. Without guarding that handler
        # (see host_session.py's on_connectionstatechange), it would tear
        # down the new, unrelated connection's state right after this.
        await asyncio.sleep(1.0)
        assert host_statuses[-1] == ("connected", "reconnect-test-ctrl-2")
    finally:
        await controller2.stop()
        await host.shutdown()


def test_second_connection_after_stop_session_reaches_verified(
    signaling_server_url: str, tmp_path: Path
) -> None:
    asyncio.run(_run_reconnect_scenario(signaling_server_url, tmp_path))


async def _run_stop_notifies_controller_scenario(url: str, tmp_path: Path) -> None:
    """Bugfix regression test: a deliberate "Остановить" on the host must
    NOT look like a dropped connection to ReconnectingController (it used
    to look like nothing at all - see the bugfix report - but the fix is
    exercised the same way either bug would have manifested: reconnect
    attempts that shouldn't happen)."""
    host = HostSession(
        url, make_identity("stopnotify-test-host"), TrustStore(tmp_path / "host"), _PASSWORD
    )
    host.require_confirmation = False
    await host.start()

    controller_identity = make_identity("stopnotify-test-ctrl")
    # Owned by this scenario, not by the wrapper: ReconnectingController.close()
    # deliberately leaves a hub it was handed alone (project plan, stage 9З) -
    # in the GUI that hub belongs to the HostSession and closing the viewer
    # must not take the host's registration down with it.
    controller_hub = SignalingHub(url, controller_identity)
    wrapper = ReconnectingController(controller_hub, controller_identity, host.device_id, _PASSWORD)
    statuses: list[tuple[str, str]] = []
    connected: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    def on_status_change(status: str, message: str) -> None:
        statuses.append((status, message))
        if status == "connected" and not connected.done():
            connected.set_result(None)

    wrapper.on_status_change = on_status_change
    await wrapper.start()
    await asyncio.wait_for(connected, timeout=_CONNECT_TIMEOUT)

    await host.stop_session()
    # The first reconnect attempt (if the bug were still there) fires after
    # a 2s backoff - wait well past that to be sure none was scheduled.
    await asyncio.sleep(6.0)

    assert not any(status == "reconnecting" for status, _ in statuses), (
        f"controller attempted to reconnect after a deliberate host-side stop: {statuses}"
    )
    underlying = wrapper._session
    assert underlying is not None
    assert underlying.host_ended_session is True

    await wrapper.close()
    await controller_hub.close()

    # Same device_id as the wrapper used - must be able to connect again
    # without anything left over from the previous attempt getting in the way.
    retry = await _connect_and_wait_for_verified(
        url, make_identity("stopnotify-test-ctrl"), host.device_id
    )
    await retry.stop()
    await host.shutdown()


def test_stop_session_notifies_controller_and_permits_same_id_reconnect(
    signaling_server_url: str, tmp_path: Path
) -> None:
    asyncio.run(_run_stop_notifies_controller_scenario(signaling_server_url, tmp_path))
