"""Integration test (project plan, stage 8Д.3): regression test for a race
found during a live acceptance run - the app quitting shortly after launch
(``on_about_to_quit`` submitting ``HostSession.shutdown()``) could race
``HostSession.start()`` still awaiting the signaling handshake, crashing
with ``AttributeError: 'NoneType' object has no attribute
'ice_servers_payload'`` (see host_session.py's ``start()`` docstring for the
full diagnosis). Identical bug to the one test_concurrent_connect_stop.py
guards against for ``ControllerSession``, applied here to ``HostSession``.

Marked ``integration`` for the same reason as test_reconnect_after_stop.py -
spawns a real signaling-server process (fixture shared via conftest.py).

Run it explicitly with:
    uv run pytest tests/test_host_session_concurrent_start_shutdown.py \\
        -m integration --override-ini=addopts=
"""

import asyncio
from pathlib import Path

import pytest
from conftest import make_identity

from app.trust import TrustStore
from app.webrtc.host_session import HostSession

pytestmark = pytest.mark.integration

_CONNECT_TIMEOUT = 30.0
_PASSWORD = "race-test-password"


async def _run_shutdown_during_start_scenario(url: str, tmp_path: Path) -> None:
    host = HostSession(url, make_identity("race-test-host2"), TrustStore(tmp_path), _PASSWORD)
    task = asyncio.create_task(host.start())
    # A single sleep(0) deterministically yields control exactly once -
    # enough for start() to run its synchronous prefix and suspend on its
    # first real await (inside signaling.connect(), doing actual socket
    # I/O) but no further - same reasoning as
    # test_concurrent_connect_stop.py's identical comment.
    await asyncio.sleep(0)
    await host.shutdown()  # races start() - must not make it raise

    try:
        await asyncio.wait_for(task, timeout=_CONNECT_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - the whole point is "must not raise"
        pytest.fail(f"start() raised during a concurrent shutdown(): {exc!r}")


def test_shutdown_during_start_does_not_raise(signaling_server_url: str, tmp_path: Path) -> None:
    asyncio.run(_run_shutdown_during_start_scenario(signaling_server_url, tmp_path))
