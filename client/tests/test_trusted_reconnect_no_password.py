"""Integration test (project plan, stage 8Б followup): a trusted device must
stay connected even when the host isn't currently accepting *password*
connections at all ("Начать" never clicked - ``host.password is None``) -
the whole point of trust is that it works independently of the password
gate.

Regression test for a real bug: ``ControllerSession._run_auth`` used to
treat the *absence* of a response on the "auth" channel exactly like a
wrong password - after ``_AUTH_TIMEOUT`` it force-closed a session that had
already verified successfully via the trust ("signature") channel.
``HostSession._run_auth`` returns immediately without sending anything when
``self.password is None`` (see host_session.py) precisely because "not
currently accepting strangers" isn't an error - but the controller side
didn't know that, and killed the working session anyway.

Run it explicitly with:
    uv run pytest tests/test_trusted_reconnect_no_password.py -m integration --override-ini=addopts=
"""

import asyncio
from pathlib import Path

import pytest
from aiortc.mediastreams import MediaStreamTrack
from conftest import make_identity

from app.trust import TrustStore
from app.webrtc.controller_session import _AUTH_TIMEOUT, ControllerSession
from app.webrtc.host_session import HostSession

pytestmark = [pytest.mark.integration]

_CONNECT_TIMEOUT = 30.0
_PASSWORD = "no-password-reconnect-test-password"
# Comfortably past _AUTH_TIMEOUT - long enough that the old, unguarded
# timeout branch in ControllerSession._run_auth would already have fired
# and torn the session down by the time this elapses.
_PAST_AUTH_TIMEOUT_MARGIN = 5.0


async def _approve(_sender_id: str) -> bool:
    return True


async def _run_scenario(url: str, tmp_path: Path, *, controller_password: str | None) -> None:
    trust_store = TrustStore(tmp_path / "host")
    host_identity = make_identity("no-pw-reconnect-test-host")
    controller_identity = make_identity("no-pw-reconnect-test-ctrl")

    host = HostSession(url, host_identity, trust_store, _PASSWORD)
    host.on_connect_request = _approve
    await host.start()

    controller = ControllerSession(url, controller_identity, host.device_id, _PASSWORD)
    first_connected: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    def on_first_status(status: str, message: str) -> None:
        if first_connected.done():
            return
        if status == "connected":
            first_connected.set_result(None)
        elif status == "failed":
            first_connected.set_exception(AssertionError(f"first connection failed: {message}"))

    controller.on_status_change = on_first_status
    await controller.start()
    await asyncio.wait_for(first_connected, timeout=_CONNECT_TIMEOUT)

    # Same reasoning as test_trusted_device_reconnect.py: the trust
    # channel's round trip can finish after the password path already
    # resolved "connected" - wait for the history record before tearing
    # this connection down, or set_trusted() below has nothing to act on.
    deadline = asyncio.get_event_loop().time() + _CONNECT_TIMEOUT
    while trust_store.find(controller.device_id) is None:
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError("trust history was never seeded for the first connection")
        await asyncio.sleep(0.05)

    await controller.stop()
    await host.stop_session()
    await asyncio.sleep(0.5)  # let capture-backend teardown settle

    trust_store.set_trusted(controller.device_id, True, source="test")

    # The scenario under test: "Начать" was never (re-)clicked for this
    # trusted reconnect - no password configured, no one to answer a popup
    # that will never even be shown (trust bypasses it entirely).
    host.password = None
    host.on_connect_request = None

    second_controller = ControllerSession(
        url, controller_identity, host.device_id, controller_password
    )
    statuses: list[tuple[str, str]] = []
    second_connected: asyncio.Future[None] = asyncio.get_event_loop().create_future()
    received_tracks: list[MediaStreamTrack] = []

    def on_second_status(status: str, message: str) -> None:
        statuses.append((status, message))
        if second_connected.done():
            return
        if status == "connected":
            second_connected.set_result(None)
        elif status == "failed":
            second_connected.set_exception(AssertionError(f"second connection failed: {message}"))

    def on_track(track: MediaStreamTrack) -> None:
        received_tracks.append(track)

    second_controller.on_status_change = on_second_status
    second_controller.on_track = on_track
    await second_controller.start()
    await asyncio.wait_for(second_connected, timeout=_CONNECT_TIMEOUT)

    # The controller reaching "connected" only means *its* side verified;
    # the host verifies independently and settles on "connected_trusted" a
    # beat later (see test_trusted_device_reconnect.py for why this must be
    # polled, not read the instant the controller connects).
    deadline = asyncio.get_event_loop().time() + _CONNECT_TIMEOUT
    while host.current_status[0] != "connected_trusted":
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError(
                f"host never reached 'connected_trusted' (stuck at {host.current_status})"
            )
        await asyncio.sleep(0.05)

    # The actual regression check: without a password configured on the
    # host, ControllerSession._run_auth never gets a response on the "auth"
    # channel and used to force-close a perfectly good, trust-verified
    # session once _AUTH_TIMEOUT elapsed. Wait comfortably past that
    # timeout and confirm nothing tore the session down.
    await asyncio.sleep(_AUTH_TIMEOUT + _PAST_AUTH_TIMEOUT_MARGIN)

    assert not any(status == "failed" for status, _ in statuses), (
        f"session was torn down after connecting: {statuses}"
    )
    assert second_controller._verified is True
    assert (
        second_controller._pc is not None and second_controller._pc.connectionState == "connected"
    )
    assert received_tracks, "no video track was ever delivered"
    assert received_tracks[0].readyState != "ended"
    assert host.current_status[0] == "connected_trusted"

    await second_controller.stop()
    await host.shutdown()


def test_trusted_reconnect_survives_no_host_password_with_controller_password(
    signaling_server_url: str, tmp_path: Path
) -> None:
    """The real production case: the GUI always sends a non-empty password
    (see connect_screen.py) even when connecting to a host that isn't
    currently accepting password connections at all."""
    asyncio.run(_run_scenario(signaling_server_url, tmp_path, controller_password=_PASSWORD))


def test_trusted_reconnect_survives_no_host_password_and_no_controller_password(
    signaling_server_url: str, tmp_path: Path
) -> None:
    """The CLI-only opt-in path (app/controller.py's --password is now
    optional) - a controller that sends no password at all still verifies
    purely via the trust channel."""
    asyncio.run(_run_scenario(signaling_server_url, tmp_path, controller_password=None))
