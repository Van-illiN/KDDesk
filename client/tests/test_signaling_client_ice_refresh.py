"""Unit tests for SignalingClient.request_ice_refresh (project plan, stage
9Н) - the actual REGISTER re-issuance round trip, coalescing, and cleanup on
failure/disconnect. No pytest-asyncio (matching the rest of client/tests):
each scenario runs via asyncio.run(). A minimal fake stands in for the
underlying websockets connection - SignalingClient only ever calls
``.send()`` on it and iterates it with ``async for``.
"""

import asyncio

import websockets
from protocol import IceServersPayload, MessageType, SignalingMessage

from app.webrtc.signaling import SignalingClient

_DEVICE_ID = "ice-refresh-test-device"


class _FakeConnection:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()

    async def send(self, text: str) -> None:
        self.sent.append(text)

    def __aiter__(self) -> "_FakeConnection":
        return self

    async def __anext__(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise websockets.ConnectionClosed(None, None)
        return item

    def push(self, text: str) -> None:
        self._incoming.put_nowait(text)

    def drop(self) -> None:
        """Simulate the connection going away mid-request."""
        self._incoming.put_nowait(None)


def _client() -> tuple[SignalingClient, _FakeConnection]:
    client = SignalingClient("ws://test", _DEVICE_ID, owner="test")
    connection = _FakeConnection()
    client._connection = connection  # type: ignore[assignment]
    client._listen_task = asyncio.ensure_future(client._listen())
    return client, connection


def _reissued_ack(ttl_seconds: int | None = 1800) -> str:
    return SignalingMessage(
        type=MessageType.REGISTER,
        sender_id="server",
        target_id=_DEVICE_ID,
        payload=IceServersPayload(servers=[], ttl_seconds=ttl_seconds).model_dump(),
    ).model_dump_json()


def test_request_ice_refresh_updates_the_payload_on_a_fresh_ack() -> None:
    async def scenario() -> None:
        client, connection = _client()

        async def responder() -> None:
            await asyncio.sleep(0)
            connection.push(_reissued_ack(1800))

        asyncio.ensure_future(responder())
        ok = await client.request_ice_refresh(timeout=1.0)

        assert ok
        assert client.ice_servers_payload is not None
        assert client.ice_servers_payload.ttl_seconds == 1800
        assert client.ice_credentials_expire_at is not None

        connection.drop()
        await client._listen_task

    asyncio.run(scenario())


def test_concurrent_requests_coalesce_into_one_register() -> None:
    """The background timer and the session-start safety net can both ask
    for a refresh at nearly the same moment - the second caller must not
    send its own REGISTER, only wait on the first's."""

    async def scenario() -> None:
        client, connection = _client()

        async def responder() -> None:
            await asyncio.sleep(0.05)
            connection.push(_reissued_ack())

        asyncio.ensure_future(responder())
        first = asyncio.ensure_future(client.request_ice_refresh(timeout=1.0))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        second = asyncio.ensure_future(client.request_ice_refresh(timeout=1.0))

        assert await first
        assert await second
        assert len(connection.sent) == 1, "a coalesced request must not send a second REGISTER"

        connection.drop()
        await client._listen_task

    asyncio.run(scenario())


def test_a_lost_connection_fails_a_pending_refresh_without_the_full_timeout() -> None:
    async def scenario() -> None:
        client, connection = _client()

        request = asyncio.ensure_future(client.request_ice_refresh(timeout=30.0))
        await asyncio.sleep(0)
        connection.drop()  # never answers - the connection just goes away

        ok = await asyncio.wait_for(request, timeout=1.0)
        assert ok is False

        await client._listen_task

    asyncio.run(scenario())


def test_a_failed_refresh_frees_the_slot_for_the_next_attempt() -> None:
    """Regression guard (project plan, stage 9Н): if the creator didn't clear
    _pending_ice_refresh on a plain timeout (server rate-limited it, or the
    ack just never arrives, with no disconnect), every later caller would
    wait on the same dead future forever instead of sending a new REGISTER."""

    async def scenario() -> None:
        client, connection = _client()

        first_ok = await client.request_ice_refresh(timeout=0.05)  # no responder - times out
        assert first_ok is False
        assert client._pending_ice_refresh is None

        async def responder() -> None:
            await asyncio.sleep(0)
            connection.push(_reissued_ack())

        asyncio.ensure_future(responder())
        second_ok = await client.request_ice_refresh(timeout=1.0)

        assert second_ok is True
        assert len(connection.sent) == 2, "the second attempt must send its own REGISTER"

        connection.drop()
        await client._listen_task

    asyncio.run(scenario())


def test_a_failed_refresh_does_not_discard_the_existing_payload() -> None:
    async def scenario() -> None:
        client, connection = _client()
        original = IceServersPayload(servers=[], ttl_seconds=3600)
        client.ice_servers_payload = original

        ok = await client.request_ice_refresh(timeout=0.05)  # no responder - times out

        assert ok is False
        assert client.ice_servers_payload is original

        connection.drop()
        await client._listen_task

    asyncio.run(scenario())
