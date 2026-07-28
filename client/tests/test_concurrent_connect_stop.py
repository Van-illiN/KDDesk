"""Integration test (project plan, stage 7.1): regression test for a race
found during the first real internet test - a double-click on
"Подключиться" (or "Назад" clicked mid-connect) could call
``ControllerSession.stop()`` on the same instance while its own ``start()``
was still awaiting the signaling handshake, crashing with
``AttributeError: 'NoneType' object has no attribute 'ice_servers_payload'``
(see controller_session.py's ``start()`` docstring for the full diagnosis).

Marked ``integration`` for the same reason as test_reconnect_after_stop.py -
spawns a real signaling-server process (fixture shared via conftest.py) and
drives real WebRTC negotiation.

Run it explicitly with:
    uv run pytest tests/test_concurrent_connect_stop.py -m integration --override-ini=addopts=
"""

import asyncio
from pathlib import Path

import pytest
from conftest import make_identity

from app.trust import TrustStore
from app.webrtc.controller_session import ControllerSession
from app.webrtc.host_session import HostSession

pytestmark = pytest.mark.integration

_CONNECT_TIMEOUT = 30.0
_PASSWORD = "race-test-password"


async def _run_stop_during_start_scenario(url: str, tmp_path: Path) -> None:
    host = HostSession(url, make_identity("race-test-host"), TrustStore(tmp_path), _PASSWORD)
    host.require_confirmation = False  # no GUI here to answer the popup
    await host.start()

    session = ControllerSession(url, make_identity("race-test-ctrl"), host.device_id, _PASSWORD)
    task = asyncio.create_task(session.start())
    # A single sleep(0) deterministically yields control exactly once -
    # enough for start() to run its synchronous prefix and suspend on its
    # first real await (inside signaling.connect(), doing actual socket
    # I/O) but no further. Not a wall-clock race: this doesn't depend on
    # machine speed the way a real-time sleep guessing "long enough to be
    # mid-handshake, short enough not to have finished" would.
    await asyncio.sleep(0)
    await session.stop()  # races start() - must not make it raise

    try:
        await asyncio.wait_for(task, timeout=_CONNECT_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - the whole point is "must not raise"
        pytest.fail(f"start() raised during a concurrent stop(): {exc!r}")

    await host.shutdown()


def test_stop_during_start_does_not_raise(signaling_server_url: str, tmp_path: Path) -> None:
    asyncio.run(_run_stop_during_start_scenario(signaling_server_url, tmp_path))
