"""Integration test (project plan, stage 9З): hosting and connecting out from
the *same* process must both work at once.

The 1.5.0 defect end to end. HostSession and ControllerSession each opened
their own SignalingClient under the same identity.device_id; the signaling
server keeps one connection per device_id and evicts the previous one on every
registration, so the two knocked each other offline in a loop and the ANSWER
landed on the host's socket, which has no handler for one. The controller waited
forever. This is the scenario that was never covered - and the one that broke.

The invariant itself is guarded by tests/test_shared_signaling_routing.py,
which is a unit test on purpose: ``release.ps1``'s gate runs ``pytest -q``, and
``addopts = "-m 'not integration'"`` would deselect this file. This one exists
to prove the same thing over real WebRTC negotiation and a real server process.

Run it explicitly with:
    uv run pytest tests/test_host_and_controller_share_signaling.py -m integration \
        --override-ini=addopts=
"""

import asyncio
from pathlib import Path

import pytest
from conftest import make_identity

from app.trust import TrustStore
from app.webrtc.host_session import HostSession
from app.webrtc.reconnecting_controller import ReconnectingController

pytestmark = pytest.mark.integration

_CONNECT_TIMEOUT = 30.0
_PASSWORD = "shared-signaling-password"


async def _wait_for_status(statuses: list[tuple[str, str]], wanted: str, timeout: float) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if any(status == wanted for status, _ in statuses):
            return
        if any(status == "failed" for status, _ in statuses):
            pytest.fail(f"connection failed before reaching {wanted!r}: {statuses}")
        await asyncio.sleep(0.1)
    pytest.fail(f"never reached {wanted!r} within {timeout}s: {statuses}")


async def _scenario(url: str, tmp_path: Path) -> None:
    # The remote machine being connected to.
    remote = HostSession(
        url, make_identity("shared-remote-host"), TrustStore(tmp_path / "remote"), _PASSWORD
    )
    remote.require_confirmation = False  # no GUI here to answer the popup
    await remote.start()

    # The local machine: hosting *and* about to connect out, both under one
    # device_id - the combination that used to be impossible.
    local_identity = make_identity("shared-local-device")
    local_host = HostSession(url, local_identity, TrustStore(tmp_path / "local"), _PASSWORD)
    local_host.require_confirmation = False
    await local_host.start()

    statuses: list[tuple[str, str]] = []
    wrapper = ReconnectingController(local_host.hub, local_identity, remote.device_id, _PASSWORD)
    wrapper.on_status_change = lambda status, message: statuses.append((status, message))

    try:
        await wrapper.start()
        # Before the fix this never arrived: the answer went to the local
        # host's socket, which drops it, and nothing else ever happened.
        await _wait_for_status(statuses, "connected", _CONNECT_TIMEOUT)

        # The local host is still listening - it was not evicted by its own
        # outgoing connection.
        host_status = local_host.current_status
        assert host_status[0] in ("waiting", "connected", "connected_trusted"), (
            f"the local host lost its registration while connecting out: {host_status}"
        )
    finally:
        await wrapper.close()
        await local_host.shutdown()
        await remote.shutdown()


def test_hosting_and_connecting_out_at_once(signaling_server_url: str, tmp_path: Path) -> None:
    asyncio.run(_scenario(signaling_server_url, tmp_path))
