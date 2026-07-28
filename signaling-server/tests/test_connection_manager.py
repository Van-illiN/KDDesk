"""Tests for ConnectionManager's fingerprint-aware duplicate handling
(project plan, stage 8А). A plain ``AsyncMock`` stands in for
``fastapi.WebSocket`` - ``ConnectionManager`` only ever calls ``.close()``/
``.send_text()`` on it, no real ASGI scope needed. No ``pytest-asyncio``
dependency in this module (matching ``client/``'s own tests) - each async
scenario is run via a plain ``asyncio.run()`` wrapper instead.
"""

import asyncio
from unittest.mock import AsyncMock

from protocol import MessageType, SignalingMessage

from app.connection_manager import ConnectionManager


def _dummy_message() -> SignalingMessage:
    return SignalingMessage(type=MessageType.OFFER, sender_id="server", target_id="device-1")


def test_first_registration_always_succeeds() -> None:
    async def scenario() -> None:
        manager = ConnectionManager()
        ws = AsyncMock()
        assert await manager.register("device-1", ws, "fingerprint-a") is True
        assert manager.is_online("device-1")

    asyncio.run(scenario())


def test_same_fingerprint_replaces_the_old_connection() -> None:
    async def scenario() -> None:
        manager = ConnectionManager()
        old_ws = AsyncMock()
        new_ws = AsyncMock()
        await manager.register("device-1", old_ws, "fingerprint-a")

        assert await manager.register("device-1", new_ws, "fingerprint-a") is True
        old_ws.close.assert_awaited_once()

    asyncio.run(scenario())


def test_different_fingerprint_is_rejected_without_touching_the_old_connection() -> None:
    async def scenario() -> None:
        manager = ConnectionManager()
        old_ws = AsyncMock()
        new_ws = AsyncMock()
        await manager.register("device-1", old_ws, "fingerprint-a")

        assert await manager.register("device-1", new_ws, "fingerprint-b") is False
        old_ws.close.assert_not_awaited()
        assert manager.is_online("device-1")  # the old connection is still registered

    asyncio.run(scenario())


def test_no_fingerprint_on_either_side_replaces_like_before_stage_8a() -> None:
    """Pre-8А clients (or anything not sending a fingerprint) must keep
    reconnecting exactly like stage 6A relies on."""

    async def scenario() -> None:
        manager = ConnectionManager()
        old_ws = AsyncMock()
        new_ws = AsyncMock()
        await manager.register("device-1", old_ws, None)

        assert await manager.register("device-1", new_ws, None) is True
        old_ws.close.assert_awaited_once()

    asyncio.run(scenario())


def test_old_connection_with_fingerprint_rejects_new_one_without() -> None:
    async def scenario() -> None:
        manager = ConnectionManager()
        old_ws = AsyncMock()
        new_ws = AsyncMock()
        await manager.register("device-1", old_ws, "fingerprint-a")

        assert await manager.register("device-1", new_ws, None) is False
        old_ws.close.assert_not_awaited()

    asyncio.run(scenario())


def test_old_connection_without_fingerprint_accepts_new_one_with_fingerprint() -> None:
    """An old client (no fingerprint) upgrading to a new one that now sends
    one - deliberately treated as the same device (see
    _fingerprints_compatible's docstring), not a takeover attempt."""

    async def scenario() -> None:
        manager = ConnectionManager()
        old_ws = AsyncMock()
        new_ws = AsyncMock()
        await manager.register("device-1", old_ws, None)

        assert await manager.register("device-1", new_ws, "fingerprint-a") is True
        old_ws.close.assert_awaited_once()

    asyncio.run(scenario())


def test_unregister_forgets_the_fingerprint_too() -> None:
    async def scenario() -> None:
        manager = ConnectionManager()
        ws = AsyncMock()
        await manager.register("device-1", ws, "fingerprint-a")
        manager.unregister("device-1", ws)

        # A different fingerprint must now succeed - nothing "remembered" after unregister.
        new_ws = AsyncMock()
        assert await manager.register("device-1", new_ws, "fingerprint-b") is True

    asyncio.run(scenario())


def test_stale_unregister_does_not_evict_the_replacing_connection() -> None:
    """Project plan, stage 8Б followup: when a device reconnects, register()
    replaces the old socket, then the *old* connection's handler runs its own
    unregister() on its way out. That late call must not wipe out the new
    registration (last-writer-wins, backwards) - it's keyed on device_id but
    belongs to a socket that's no longer current."""

    async def scenario() -> None:
        manager = ConnectionManager()
        old_ws = AsyncMock()
        new_ws = AsyncMock()
        await manager.register("device-1", old_ws, "fingerprint-a")
        await manager.register("device-1", new_ws, "fingerprint-a")  # replaces old_ws

        manager.unregister("device-1", old_ws)  # old connection's late teardown

        # The replacing connection must still be online and reachable.
        assert manager.is_online("device-1")
        assert await manager.send_to("device-1", _dummy_message()) is True
        new_ws.send_text.assert_awaited_once()

    asyncio.run(scenario())
