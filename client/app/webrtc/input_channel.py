"""Controller-side wrapper around the WebRTC input DataChannel."""

import logging
import time

from aiortc import InvalidStateError, RTCDataChannel
from protocol import InputEvent

logger = logging.getLogger(__name__)

_MOUSE_MOVE_MIN_INTERVAL = 1 / 60


class InputChannel:
    """Sends :class:`InputEvent` over an ``RTCDataChannel``, with throttling.

    WebRTC/signaling work runs on ``AsyncBridge``'s background thread, not
    the Qt/GUI thread (project plan, stage 7Ф) - callers driven directly by
    Qt event handlers (``ViewerWindow``) must dispatch to :meth:`send_event`
    via ``AsyncBridge.call_soon`` rather than calling it inline, since
    ``RTCDataChannel.send()`` isn't safe to call from any thread but the one
    running the peer connection's event loop.
    """

    def __init__(self, channel: RTCDataChannel) -> None:
        self._channel = channel
        self._last_move_ts = 0.0
        # Stays False until ControllerSession's E2EE verification succeeds
        # (see app/webrtc/verification.py) - nothing should be sent to a
        # host whose identity hasn't been checked against the password yet.
        self.enabled = False

    def send_event(self, event: InputEvent) -> None:
        if not self.enabled:
            return
        if event.type == "mouse_move":
            now = time.monotonic()
            if now - self._last_move_ts < _MOUSE_MOVE_MIN_INTERVAL:
                return
            self._last_move_ts = now

        if self._channel.readyState != "open":
            return
        try:
            self._channel.send(event.model_dump_json())
        except InvalidStateError:
            # Narrow race: readyState can flip between the check above and
            # send() itself (e.g. the connection closing concurrently).
            logger.debug("Dropped input event: channel closed mid-send.")
