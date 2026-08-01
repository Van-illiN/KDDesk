"""Integration test (project plan, stage 8Б): a device trusted after a
first password-verified connection can reconnect via the trust
(challenge-response signature) path alone - no password, no confirmation
popup - end to end through a real signaling server and real WebRTC
negotiation.

Run it explicitly with:
    uv run pytest tests/test_trusted_device_reconnect.py -m integration --override-ini=addopts=
"""

import asyncio
from pathlib import Path

import pytest
from conftest import make_identity

from app.trust import TrustStore
from app.webrtc.controller_session import ControllerSession
from app.webrtc.host_session import HostSession

# Root cause (project plan, stage 8Б followup) turned out NOT to be a real
# drop at all: the test used to read the *host's* status the instant the
# *controller* reported "connected", racing the host's own verification and
# catching a stale "waiting". The dramatic "signaling WebSocket drops / DTLS
# closed on both sides" seen alongside it was pure test-teardown noise -
# asyncio.run() cancelling the still-running _listen tasks once the early
# assertion had already failed (a cancel that _listen used to misreport as a
# disconnect). Separately, even once the host caught up it settled on
# "connected" rather than "connected_trusted", because the password HMAC
# exchange reliably beats the sequential trust challenge-response. Both are
# fixed now (host status is polled until it settles; the trust route upgrades
# "connected" -> "connected_trusted" - see host_session.py's _mark_verified),
# so the xfail is gone.
pytestmark = [pytest.mark.integration]

_CONNECT_TIMEOUT = 30.0
_PASSWORD = "trust-reconnect-test-password"


async def _approve(_sender_id: str) -> bool:
    return True


async def _run_trusted_reconnect_scenario(url: str, tmp_path: Path) -> None:
    trust_store = TrustStore(tmp_path / "host")
    host_identity = make_identity("trust-reconnect-test-host")
    controller_identity = make_identity("trust-reconnect-test-ctrl")

    host = HostSession(url, host_identity, trust_store, _PASSWORD)
    # require_confirmation stays True (the default) deliberately - the
    # first connection still needs the popup answered (see on_connect_request
    # below); the point of this test is that the *second* connection, on the
    # trust path, never touches it at all (see below, where it's unset).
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

    # History is only seeded once the "trust" channel's own challenge-
    # response round trip lands (see host_session.py's _run_auth, around
    # its call to record_successful_session) - it runs concurrently with,
    # and can finish later than, the password path that resolves
    # "first_connected" above. Wait for it here, *before* tearing the
    # session down: stop_session() cancels the host's still-running
    # _trust_check_task (needed elsewhere to stop pc.close() from hanging -
    # see PROJECT_PLAN.md), which would permanently kill this round trip
    # mid-flight rather than just delay it, and no amount of polling after
    # the fact would help.
    deadline = asyncio.get_event_loop().time() + _CONNECT_TIMEOUT
    while trust_store.find(controller.device_id) is None:
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError("trust history was never seeded for the first connection")
        await asyncio.sleep(0.05)

    await controller.stop()
    await host.stop_session()
    await asyncio.sleep(0.5)  # let capture-backend teardown settle

    # The explicit human action that grants trust (project plan, stage 8Б -
    # nothing does this automatically just because a password check passed).
    trust_store.set_trusted(controller.device_id, True, source="test")

    # Second connection: same identities, but no on_connect_request handler
    # at all this time - if it fell through to the ordinary stranger/popup
    # path, HostSession's own fail-safe ("no UI to answer, decline" - see
    # _try_admit_stranger's docstring) would reject it. Reaching
    # "connected_trusted" here proves the trust path really did bypass the
    # popup and password, not just that confirmation happened to be granted
    # again.
    host.on_connect_request = None

    second_controller = ControllerSession(url, controller_identity, host.device_id, _PASSWORD)
    second_connected: asyncio.Future[None] = asyncio.get_event_loop().create_future()

    def on_second_status(status: str, message: str) -> None:
        if second_connected.done():
            return
        if status == "connected":
            second_connected.set_result(None)
        elif status == "failed":
            second_connected.set_exception(AssertionError(f"second connection failed: {message}"))

    second_controller.on_status_change = on_second_status
    await second_controller.start()
    await asyncio.wait_for(second_connected, timeout=_CONNECT_TIMEOUT)

    # The controller reaching "connected" only means *its* side verified. The
    # host verifies independently, and on a trusted reconnect settles on
    # "connected_trusted" via the trust channel's challenge-response - which
    # finishes a beat after the "auth" channel's simultaneous password-HMAC
    # exchange that first marks the session plain "connected" (the trust
    # route then upgrades it - see host_session.py's _mark_verified). Poll for
    # the host to reach that final status instead of reading it the instant
    # the controller connects: doing the latter raced the host's own
    # verification and saw a stale "waiting", which is what made this test
    # look like a mid-session drop (it never was - see this file's history).
    deadline = asyncio.get_event_loop().time() + _CONNECT_TIMEOUT
    while host.current_status[0] != "connected_trusted":
        if asyncio.get_event_loop().time() >= deadline:
            raise AssertionError(
                f"host never reached 'connected_trusted' (stuck at {host.current_status})"
            )
        await asyncio.sleep(0.05)

    await second_controller.stop()
    await host.shutdown()


def test_trusted_device_reconnects_without_popup_or_password(
    signaling_server_url: str, tmp_path: Path
) -> None:
    asyncio.run(_run_trusted_reconnect_scenario(signaling_server_url, tmp_path))
