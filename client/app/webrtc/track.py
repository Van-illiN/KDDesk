"""WebRTC video track that streams the local screen."""

import asyncio
import logging
import time
from collections import deque
from typing import cast

import cv2
import numpy as np
import numpy.typing as npt
from aiortc import VideoStreamTrack
from aiortc.mediastreams import MediaStreamError
from av import VideoFrame

from app.capture.base import CaptureClosedError, ScreenCaptureBackend
from app.capture.factory import create_capture_backend

logger = logging.getLogger(__name__)

# aiortc paces recv() to ~30fps by default (see VideoStreamTrack.next_timestamp),
# so a healthy interval between calls is close to this.
_TARGET_FRAME_INTERVAL = 1 / 30
# Sustained interval this much above target means capture+encode can't keep
# up (frames queuing/backlogging) - that's what shows up as viewer lag.
_OVERLOAD_INTERVAL = _TARGET_FRAME_INTERVAL * 1.5
# Only switch back to full resolution once comfortably under budget, not
# right at the edge - avoids flapping back and forth every few frames.
_RECOVER_INTERVAL = _TARGET_FRAME_INTERVAL * 1.1
_SAMPLE_WINDOW = 45  # ~1.5s of frames at target rate
_MIN_SECONDS_BETWEEN_SWITCHES = 5.0
_DOWNSCALED_MAX_WIDTH = 1280
# Placeholder frame size shown before E2EE verification (project plan,
# stage 5) succeeds - deliberately small and fixed, not the real screen
# size, so nothing about the actual screen leaks while a wrong password (or
# a MITM without the password) hasn't been ruled out yet.
_PLACEHOLDER_SIZE = (640, 360)  # (width, height)


def _downscale(frame: npt.NDArray[np.uint8], max_width: int) -> npt.NDArray[np.uint8]:
    height, width = frame.shape[:2]
    if width <= max_width:
        return frame
    scale = max_width / width
    new_size = (max_width, int(height * scale))
    return cast("npt.NDArray[np.uint8]", cv2.resize(frame, new_size, interpolation=cv2.INTER_AREA))


def _placeholder_frame() -> npt.NDArray[np.uint8]:
    width, height = _PLACEHOLDER_SIZE
    return np.zeros((height, width, 3), dtype=np.uint8)


class ScreenShareTrack(VideoStreamTrack):
    """A ``VideoStreamTrack`` that emits frames captured from the local screen.

    Automatically downscales to ``_DOWNSCALED_MAX_WIDTH`` wide when the host
    can't keep up with the target frame rate (capture+encode falling behind
    shows up as a growing gap between recv() calls), and switches back to
    the native resolution once the load subsides. This trades picture
    sharpness for responsiveness on a struggling host, without needing a
    user-facing setting.

    ``verified`` gates real screen capture entirely (see
    ``_PLACEHOLDER_SIZE``'s docstring) - HostSession sets it to True only
    after the "auth" DataChannel's E2EE handshake succeeds.
    """

    kind = "video"

    def __init__(self, backend: ScreenCaptureBackend | None = None) -> None:
        super().__init__()
        self._backend = backend or create_capture_backend()
        self._last_recv_at: float | None = None
        self._recent_intervals: deque[float] = deque(maxlen=_SAMPLE_WINDOW)
        self._downscaled = False
        self._last_switch_at = 0.0
        self._stopped = False
        self.verified = False

    async def recv(self) -> VideoFrame:
        # aiortc's RTCRtpSender pulls frames in a loop and only stops once
        # recv() raises MediaStreamError - it can (and does) call recv() again
        # after stop() closed the backend, since it doesn't inspect readyState
        # itself. Ending cleanly here is the contract: neither hang on a
        # closed backend nor let a CaptureClosedError escape as a raw
        # traceback (see ScreenShareTrack.stop / ScreenCaptureBackend).
        if self._stopped or self._backend.closed:
            raise MediaStreamError

        pts, time_base = await self.next_timestamp()

        if not self.verified:
            frame_rgb = _placeholder_frame()
        else:
            now = time.monotonic()
            if self._last_recv_at is not None:
                self._recent_intervals.append(now - self._last_recv_at)
                self._maybe_adjust_scale(now)
            self._last_recv_at = now

            loop = asyncio.get_event_loop()
            # Screen capture is a blocking, synchronous call: run it in the
            # default executor so it never blocks aiortc's event loop.
            try:
                frame_bgr = await loop.run_in_executor(None, self._backend.get_frame)
            except CaptureClosedError as exc:
                # stop() closed the backend while this grab was in flight -
                # end the track rather than surfacing the race as an error.
                raise MediaStreamError from exc
            if self._downscaled:
                frame_bgr = _downscale(frame_bgr, _DOWNSCALED_MAX_WIDTH)
            frame_rgb = cast("npt.NDArray[np.uint8]", cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB))

        video_frame = VideoFrame.from_ndarray(frame_rgb, format="rgb24")
        video_frame.pts = pts
        video_frame.time_base = time_base
        return video_frame

    def _maybe_adjust_scale(self, now: float) -> None:
        if len(self._recent_intervals) < _SAMPLE_WINDOW:
            return
        if now - self._last_switch_at < _MIN_SECONDS_BETWEEN_SWITCHES:
            return
        avg_interval = sum(self._recent_intervals) / len(self._recent_intervals)

        if not self._downscaled and avg_interval > _OVERLOAD_INTERVAL:
            self._downscaled = True
            self._last_switch_at = now
            self._recent_intervals.clear()
            logger.info(
                "Host falling behind target frame rate (avg %.0fms/frame) - "
                "downscaling video to %dpx wide",
                avg_interval * 1000,
                _DOWNSCALED_MAX_WIDTH,
            )
        elif self._downscaled and avg_interval < _RECOVER_INTERVAL:
            self._downscaled = False
            self._last_switch_at = now
            self._recent_intervals.clear()
            logger.info(
                "Host keeping up again (avg %.0fms/frame) - restoring native resolution",
                avg_interval * 1000,
            )

    def stop(self) -> None:
        self._stopped = True
        super().stop()
        self._backend.close()
