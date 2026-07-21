"""Integration test (project plan, stage 8А): a second HostSession trying to
register the same device_id under a *different* public key fingerprint must
be refused end to end - through the real signaling server, not just at the
ConnectionManager unit level (see signaling-server/tests/
test_connection_manager.py for that).

Run it explicitly with:
    uv run pytest tests/test_duplicate_device_id.py -m integration --override-ini=addopts=
"""

import asyncio

import pytest

from app.webrtc.host_session import HostSession

pytestmark = pytest.mark.integration

_CONNECT_TIMEOUT = 30.0
_PASSWORD = "duplicate-id-test-password"


async def _run_duplicate_device_id_scenario(url: str) -> None:
    device_id = "dup-id-test-host"

    first = HostSession(url, device_id, _PASSWORD, public_key_fingerprint="fingerprint-a")
    first_statuses: list[tuple[str, str | None]] = []
    first.on_status_change = lambda status, detail: first_statuses.append((status, detail))
    await first.start()
    assert first_statuses[-1] == ("waiting", None)

    second = HostSession(url, device_id, _PASSWORD, public_key_fingerprint="fingerprint-b")
    second_failed: asyncio.Future[str] = asyncio.get_event_loop().create_future()

    def on_second_status(status: str, detail: str | None) -> None:
        if status == "failed" and not second_failed.done():
            second_failed.set_result(detail or "")

    second.on_status_change = on_second_status
    await second.start()

    message = await asyncio.wait_for(second_failed, timeout=_CONNECT_TIMEOUT)
    assert message  # human-readable message, not empty

    # The first session was never touched - still registered under the same ID.
    await asyncio.sleep(0.2)
    assert first_statuses[-1] == ("waiting", None)

    await first.shutdown()
    await second.shutdown()


def test_duplicate_device_id_with_different_fingerprint_is_rejected(
    signaling_server_url: str,
) -> None:
    asyncio.run(_run_duplicate_device_id_scenario(signaling_server_url))
