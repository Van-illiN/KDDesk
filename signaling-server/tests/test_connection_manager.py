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
    belongs to a socket that's no longer current.

    Note this only covers the late call arriving *after* register() has fully
    returned. The harder case - the old handler waking up while register() is
    still inside ``await existing.close()`` - is
    test_device_stays_online_while_the_replaced_connection_closes below."""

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


def test_device_stays_online_while_the_replaced_connection_closes() -> None:
    """Project plan, stage 9З: replacing a connection must be atomic with
    respect to the event loop.

    ``await existing.close()`` is a suspension point, and the socket it closes
    is exactly the one whose handler is sitting in ``websocket_endpoint``'s
    ``finally: manager.unregister(device_id, websocket)``. If the new socket
    isn't in ``_connections`` *before* that await, the woken-up handler sees
    itself still on record, sails past unregister()'s identity guard and pops
    the entry - leaving the device offline for as long as the close takes.
    Anything relayed through ``send_to`` in that window is answered with
    PEER_UNAVAILABLE even though the device is connected and registered.

    Simulated here by making close() itself run the old handler's teardown,
    which is the worst-case interleaving of that same race.
    """

    async def scenario() -> None:
        manager = ConnectionManager()
        old_ws = AsyncMock()
        new_ws = AsyncMock()
        await manager.register("device-1", old_ws, "fingerprint-a")

        online_during_close: list[bool] = []

        async def close_and_tear_down_the_old_handler() -> None:
            manager.unregister("device-1", old_ws)
            online_during_close.append(manager.is_online("device-1"))

        old_ws.close.side_effect = close_and_tear_down_the_old_handler

        assert await manager.register("device-1", new_ws, "fingerprint-a") is True
        old_ws.close.assert_awaited_once()

        # The device must never blink offline while its replaced socket closes.
        assert online_during_close == [True]

        # ... and the new socket is the one that actually receives traffic.
        assert manager.is_online("device-1")
        assert await manager.send_to("device-1", _dummy_message()) is True
        new_ws.send_text.assert_awaited_once()
        old_ws.send_text.assert_not_awaited()

    asyncio.run(scenario())


def test_unregister_during_a_later_registration_is_a_noop() -> None:
    """The symmetric case: B is already the replacement for A, and B's own
    teardown fires while C is registering. C must win, and the device must
    stay online throughout - same invariant, one link further down the chain.
    """

    async def scenario() -> None:
        manager = ConnectionManager()
        ws_a = AsyncMock()
        ws_b = AsyncMock()
        ws_c = AsyncMock()
        await manager.register("device-1", ws_a, "fingerprint-a")
        await manager.register("device-1", ws_b, "fingerprint-a")

        online_during_close: list[bool] = []

        async def close_and_tear_down_b() -> None:
            manager.unregister("device-1", ws_b)
            online_during_close.append(manager.is_online("device-1"))

        ws_b.close.side_effect = close_and_tear_down_b

        assert await manager.register("device-1", ws_c, "fingerprint-a") is True

        assert online_during_close == [True]
        assert manager.is_online("device-1")
        assert await manager.send_to("device-1", _dummy_message()) is True
        ws_c.send_text.assert_awaited_once()

    asyncio.run(scenario())


def test_a_failing_close_does_not_roll_back_a_completed_registration() -> None:
    """Closing an already-dead socket can raise. That must not undo the
    registration that already succeeded - the new connection is live and the
    old one is, one way or another, gone."""

    async def scenario() -> None:
        manager = ConnectionManager()
        old_ws = AsyncMock()
        new_ws = AsyncMock()
        await manager.register("device-1", old_ws, "fingerprint-a")
        old_ws.close.side_effect = RuntimeError("socket already closed")

        assert await manager.register("device-1", new_ws, "fingerprint-a") is True
        assert manager.is_online("device-1")
        assert await manager.send_to("device-1", _dummy_message()) is True

    asyncio.run(scenario())
