"""KDDesk signaling server entrypoint."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from protocol import (
    PUBLIC_KEY_FINGERPRINT_QUERY_PARAM,
    IceServerEntry,
    IceServersPayload,
    MessageType,
    SignalingMessage,
)
from pydantic import ValidationError
from websockets.exceptions import ConnectionClosedError

from app.config import load_settings
from app.connection_manager import ConnectionManager
from app.rate_limiter import OfferRateLimiter
from app.turn_credentials import generate_turn_credentials

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


def _handle_loop_exception(loop: asyncio.AbstractEventLoop, context: dict[str, object]) -> None:
    """Downgrades uvicorn/websockets' own internal keepalive-ping-timeout
    noise (project plan, stage 7Ф) to a one-line WARNING.

    A dead client is detected by the websockets library's own ping/pong
    keepalive, running in a task uvicorn schedules internally - separately
    from whatever task is running our websocket_endpoint() below, so a
    try/except around that function can't catch it. This is the one place
    such an exception is guaranteed to surface (asyncio routes every
    unretrieved Task/Future exception through the loop's exception handler).
    device_id isn't available here - the per-connection context is already
    gone by this point - see websocket_endpoint()'s own except clause for
    the (best-effort) case where it is.
    """
    exception = context.get("exception")
    if isinstance(exception, ConnectionClosedError):
        logger.warning("WebSocket keepalive check failed for a client: %s", exception)
        return
    loop.default_exception_handler(context)  # don't swallow real errors


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    asyncio.get_running_loop().set_exception_handler(_handle_loop_exception)
    yield


app = FastAPI(title="KDDesk Signaling Server", lifespan=_lifespan)
manager = ConnectionManager()
offer_rate_limiter = OfferRateLimiter()
# Re-issuance of ICE/TURN credentials over an already-open connection
# (project plan, stage 9Н) - a client re-sends REGISTER instead of a fresh
# connect. max_attempts=2, not 1: the client already coalesces concurrent
# refresh requests into a single REGISTER, but a spare attempt is cheaper
# than debugging a relay that silently never comes back up because a
# legitimate retry got rate-limited.
register_rate_limiter = OfferRateLimiter(max_attempts=2, window_seconds=60.0)
settings = load_settings()

_SERVER_SENDER_ID = "server"


def _ice_servers_for(device_id: str) -> IceServersPayload:
    """Build the ICE server list sent to ``device_id`` on registration.

    STUN is always included (project plan, stage 7.0 - see
    app/config.py's default). TURN is only added if the server has both a
    URL and a shared secret configured - this is the one place that must
    keep the pre-stage-7 LAN/VPN behavior identical when no ``KDDESK_*``
    variables are set at all.
    """
    servers = [IceServerEntry(urls=settings.stun_urls)] if settings.stun_urls else []
    ttl_seconds = None
    if settings.turn_configured:
        creds = generate_turn_credentials(
            device_id, settings.turn_secret, settings.turn_ttl_seconds, settings.turn_urls
        )
        servers.append(
            IceServerEntry(urls=creds.urls, username=creds.username, credential=creds.credential)
        )
        ttl_seconds = settings.turn_ttl_seconds
    return IceServersPayload(servers=servers, ttl_seconds=ttl_seconds)


async def _send_register_ack(websocket: WebSocket, device_id: str) -> None:
    await websocket.send_text(
        SignalingMessage(
            type=MessageType.REGISTER,
            sender_id=_SERVER_SENDER_ID,
            target_id=device_id,
            payload=_ice_servers_for(device_id).model_dump(),
        ).model_dump_json()
    )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.websocket("/ws/{device_id}")
async def websocket_endpoint(websocket: WebSocket, device_id: str) -> None:
    await websocket.accept()
    fingerprint = websocket.query_params.get(PUBLIC_KEY_FINGERPRINT_QUERY_PARAM)
    if not await manager.register(device_id, websocket, fingerprint):
        # Project plan, stage 8А: a live connection under this device_id
        # has a different (or no) fingerprint on record - refuse this one
        # instead of silently evicting it. Not entering the try/finally
        # below at all: the existing connection is still registered, so we
        # must not call manager.unregister(device_id) on our way out.
        logger.warning(
            "Rejected registration for device %s: already in use by a different device",
            device_id,
        )
        await websocket.send_text(
            SignalingMessage(
                type=MessageType.ERROR,
                sender_id=_SERVER_SENDER_ID,
                payload={"message": "Этот ID уже используется другим устройством."},
            ).model_dump_json()
        )
        await websocket.close()
        return

    await _send_register_ack(websocket, device_id)

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                message = SignalingMessage.model_validate_json(raw)
            except ValidationError:
                logger.warning("Invalid message from %s, ignoring", device_id)
                await websocket.send_text(
                    SignalingMessage(
                        type=MessageType.ERROR,
                        sender_id=_SERVER_SENDER_ID,
                        payload={"message": "invalid message"},
                    ).model_dump_json()
                )
                continue

            # The server is the source of truth for who sent a message, not
            # whatever the client happened to put in the envelope.
            message.sender_id = device_id

            if message.type is MessageType.REGISTER:
                # Re-issuance of ICE/TURN credentials over the already-open
                # connection (project plan, stage 9Н) - not a fresh
                # registration, so manager.register() is deliberately not
                # called again here: this socket is already registered, and
                # re-registering would run into the stage 8А fingerprint
                # check against itself.
                if not register_rate_limiter.allow(device_id, device_id):
                    logger.warning(
                        "Ignoring ICE credential re-issuance request from %s: rate limited",
                        device_id,
                    )
                    continue
                await _send_register_ack(websocket, device_id)
                logger.info(
                    "Reissued ICE credentials for %s (ttl_seconds=%s)",
                    device_id,
                    settings.turn_ttl_seconds if settings.turn_configured else None,
                )
                continue

            if message.target_id is None:
                await manager.send_to(
                    device_id,
                    SignalingMessage(
                        type=MessageType.ERROR,
                        sender_id=_SERVER_SENDER_ID,
                        payload={"message": "message is missing target_id"},
                    ),
                )
                continue

            if message.type is MessageType.OFFER and not offer_rate_limiter.allow(
                device_id, message.target_id
            ):
                logger.warning("Rate limit exceeded: %s -> %s", device_id, message.target_id)
                await manager.send_to(
                    device_id,
                    SignalingMessage(
                        type=MessageType.ERROR,
                        sender_id=_SERVER_SENDER_ID,
                        payload={"message": "Слишком много попыток подключения, попробуй позже."},
                    ),
                )
                continue

            if not await manager.send_to(message.target_id, message):
                await manager.send_to(
                    device_id,
                    SignalingMessage(
                        type=MessageType.PEER_UNAVAILABLE,
                        sender_id=_SERVER_SENDER_ID,
                        target_id=message.target_id,
                        payload={"target_id": message.target_id},
                    ),
                )
    except WebSocketDisconnect:
        logger.info("Device %s disconnected", device_id)
    except ConnectionClosedError as exc:
        # Best-effort: in case a keepalive-ping-timeout ever does propagate
        # here instead of (or in addition to) triggering
        # _handle_loop_exception above, log it once, with the device_id that
        # handler can't reach, instead of leaking a full traceback.
        logger.warning("Device %s disconnected (connection error): %s", device_id, exc)
    finally:
        # Pass the socket so a *replaced* connection's late teardown can't
        # unregister the connection that replaced it (see unregister's
        # docstring). Skipped entirely on the rejected-registration path
        # above (that returns before entering this try) - this device_id's
        # existing registration belongs to a different socket there.
        manager.unregister(device_id, websocket)
