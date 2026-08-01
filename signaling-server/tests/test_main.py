"""Tests for the signaling server's WebSocket message loop (project plan,
stage 9Н) - REGISTER re-issuance of ICE/TURN credentials over an
already-open connection. A plain AsyncMock stands in for fastapi.WebSocket,
matching test_connection_manager.py's own pattern - no TestClient/httpx
dependency, no pytest-asyncio, each scenario wrapped in asyncio.run().

Device IDs are unique per test rather than resetting the module-level
``manager``/``register_rate_limiter`` singletons between tests - both are
keyed by device_id, so distinct IDs give each test a clean slate without
reaching into shared state other tests may be relying on.
"""

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect
from protocol import IceServersPayload, MessageType, SignalingMessage

from app import main as main_module
from app.config import Settings


def _make_ws(incoming: list[Any]) -> AsyncMock:
    ws = AsyncMock()
    ws.query_params = {}
    ws.receive_text.side_effect = incoming
    sent: list[str] = []
    ws.sent = sent
    ws.send_text.side_effect = lambda text: sent.append(text)
    return ws


def _register(device_id: str) -> str:
    return SignalingMessage(type=MessageType.REGISTER, sender_id=device_id).model_dump_json()


def test_reregister_over_open_socket_gets_a_fresh_ack_not_a_target_id_error() -> None:
    async def scenario() -> None:
        device_id = "device-9n-reissue"
        ws = _make_ws([_register(device_id), WebSocketDisconnect()])
        await main_module.websocket_endpoint(ws, device_id)

        assert len(ws.sent) == 2, "expected the initial ack plus one reissued ack"
        for raw in ws.sent:
            ack = SignalingMessage.model_validate_json(raw)
            assert ack.type is MessageType.REGISTER
            assert ack.payload is not None
            IceServersPayload.model_validate(ack.payload)  # must not raise

    asyncio.run(scenario())


def test_third_reregister_within_a_minute_is_rate_limited(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        device_id = "device-9n-ratelimit"
        ws = _make_ws(
            [
                _register(device_id),
                _register(device_id),
                _register(device_id),
                WebSocketDisconnect(),
            ]
        )
        with caplog.at_level("WARNING", logger="app.main"):
            await main_module.websocket_endpoint(ws, device_id)

        # Initial ack + 2 allowed reissuances (max_attempts=2) = 3 acks; the
        # third REGISTER is dropped silently - no 4th ack, no ERROR message.
        assert len(ws.sent) == 3
        for raw in ws.sent:
            ack = SignalingMessage.model_validate_json(raw)
            assert ack.type is MessageType.REGISTER
        assert any("rate limited" in record.getMessage() for record in caplog.records)

    asyncio.run(scenario())


def test_ttl_seconds_present_when_turn_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    # settings is built once at import time (app/main.py), so a test must
    # patch app.main.settings directly - setting KDDESK_* env vars here would
    # have no effect on the already-loaded module-level object.
    monkeypatch.setattr(
        main_module,
        "settings",
        Settings(
            stun_urls=["stun:stun.example.com"],
            turn_urls=["turn:turn.example.com"],
            turn_secret="s3cr3t",
            turn_ttl_seconds=1800,
        ),
    )

    async def scenario() -> int | None:
        device_id = "device-9n-turn"
        ws = _make_ws([WebSocketDisconnect()])
        await main_module.websocket_endpoint(ws, device_id)
        ack = SignalingMessage.model_validate_json(ws.sent[0])
        payload = IceServersPayload.model_validate(ack.payload)
        return payload.ttl_seconds

    assert asyncio.run(scenario()) == 1800


def test_ttl_seconds_absent_without_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        main_module,
        "settings",
        Settings(
            stun_urls=["stun:stun.example.com"], turn_urls=[], turn_secret="", turn_ttl_seconds=3600
        ),
    )

    async def scenario() -> int | None:
        device_id = "device-9n-no-turn"
        ws = _make_ws([WebSocketDisconnect()])
        await main_module.websocket_endpoint(ws, device_id)
        ack = SignalingMessage.model_validate_json(ws.sent[0])
        payload = IceServersPayload.model_validate(ack.payload)
        return payload.ttl_seconds

    assert asyncio.run(scenario()) is None
