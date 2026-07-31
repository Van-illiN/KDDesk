"""WebRTC video track that streams the local screen."""

import asyncio
import logging
import time
from collections import deque
from fractions import Fraction
from typing import cast

import cv2
import numpy as np
import numpy.typing as npt
from aiortc import VideoStreamTrack
from aiortc.mediastreams import VIDEO_CLOCK_RATE, VIDEO_TIME_BASE, MediaStreamError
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
# Project plan, stage 9Б: a resolution ladder (native -> 1600 -> 1280 wide)
# instead of one on/off threshold. `None` means native (no downscale).
# 1280 is a hard floor - never step below it, even if the host can't keep
# up at all: a low-fps but readable picture beats a smooth but mushy one.
_RESOLUTION_LADDER: tuple[int | None, ...] = (None, 1600, 1280)
# Stepping *up* a level only happens this long after we last stepped *down
# from that same level* - stepping down stays immediate (it's protecting
# against real overload). Without this asymmetric cooldown, a host
# hovering right at the threshold flaps between levels every few seconds;
# each flap forces aiortc to recreate the VP8 encoder context (width
# change), i.e. a new keyframe and a visible jump - the "safety net"
# ends up causing part of the choppiness it was meant to prevent.
_UPGRADE_COOLDOWN = 30.0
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
    # INTER_LINEAR, not INTER_AREA (project plan, stage 9Б): downscaling
    # only ever kicks in once the host is already falling behind target -
    # spending half the frame budget on interpolation quality is the wrong
    # trade there (16.7ms vs 3.3ms on a 1920x1200 frame), and the visual
    # difference at the ~1.5x scale factors used here is negligible.
    resized = cv2.resize(frame, new_size, interpolation=cv2.INTER_LINEAR)
    return cast("npt.NDArray[np.uint8]", resized)


def _placeholder_frame() -> npt.NDArray[np.uint8]:
    width, height = _PLACEHOLDER_SIZE
    return np.zeros((height, width, 3), dtype=np.uint8)


class ScreenShareTrack(VideoStreamTrack):
    """A ``VideoStreamTrack`` that emits frames captured from the local screen.

    Automatically downscales along ``_RESOLUTION_LADDER`` when the host
    can't keep up with the target frame rate (capture+encode falling behind
    shows up as a growing gap between recv() calls), and steps back up once
    the load subsides. This trades picture sharpness for responsiveness on
    a struggling host, without needing a user-facing setting.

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
        self._level = 0  # index into _RESOLUTION_LADDER; 0 = native
        # Project plan, stage 9Б: per-level cooldown for stepping back up -
        # keyed by the level we'd be stepping *back into*, valued by the
        # monotonic time we last stepped *away* from it.
        self._last_downgrade_from: dict[int, float] = {}
        self._stopped = False
        self.verified = False
        # Project plan, stage 9Б: pts derived from time.monotonic() instead
        # of aiortc's fixed 1/30s-per-call step - see next_timestamp().
        self._pts_start: float | None = None
        self._next_frame_at: float | None = None

    async def next_timestamp(self) -> tuple[int, Fraction]:
        # Overrides VideoStreamTrack.next_timestamp (aiortc) rather than
        # using it as-is: the stock implementation advances pts by a fixed
        # 1/30s every call regardless of how long the previous frame
        # actually took to produce - a 245ms frame still only advances pts
        # by 33ms, and that drift never gets paid back. pts here is derived
        # from time.monotonic() instead, so it honestly reflects real
        # frame timing - a prerequisite for stage 9Е (a playback buffer
        # keyed on timestamps is meaningless if the timestamps lie).
        #
        # The stock method also paces recv() to ~30fps via asyncio.sleep -
        # that has to be preserved too, or recv() turns into a tight loop
        # the moment duplicate frames (stage 9А) return instantly. Pacing
        # is scheduled off the target time itself (`max(now,
        # self._next_frame_at)`), not accumulated per-call, so a slow frame
        # never triggers a catch-up burst of back-to-back frames afterward.
        if self.readyState != "live":
            raise MediaStreamError
        now = time.monotonic()
        if self._pts_start is None:
            self._pts_start = now
            self._next_frame_at = now
        else:
            assert self._next_frame_at is not None
            wait = self._next_frame_at - now
            if wait > 0:
                await asyncio.sleep(wait)
                now = time.monotonic()
        self._next_frame_at = max(now, self._next_frame_at) + _TARGET_FRAME_INTERVAL
        pts = int((now - self._pts_start) * VIDEO_CLOCK_RATE)
        return pts, VIDEO_TIME_BASE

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
            frame_bgr = _placeholder_frame()
        else:
            loop = asyncio.get_event_loop()
            # Screen capture is a blocking, synchronous call: run it in the
            # default executor so it never blocks aiortc's event loop.
            try:
                frame_bgr, is_duplicate = await loop.run_in_executor(None, self._backend.get_frame)
            except CaptureClosedError as exc:
                # stop() closed the backend while this grab was in flight -
                # end the track rather than surfacing the race as an error.
                raise MediaStreamError from exc

            # Project plan, stage 9Б: a duplicate frame is returned
            # instantly (stage 9А), which would otherwise look like "the
            # host is keeping up great" in the average-interval stats and
            # mask genuinely slow real frames. self._last_recv_at still
            # advances on every call (duplicate or not) so the interval
            # recorded for the next real frame reflects "time since the
            # last recv() call", not "time since the last real frame" -
            # the latter would make an idle desktop look like overload the
            # moment the screen finally changes.
            now = time.monotonic()
            if not is_duplicate and self._last_recv_at is not None:
                self._recent_intervals.append(now - self._last_recv_at)
                self._maybe_adjust_scale(now)
            self._last_recv_at = now

            max_width = _RESOLUTION_LADDER[self._level]
            if max_width is not None:
                frame_bgr = _downscale(frame_bgr, max_width)

        # No cvtColor(BGR2RGB) any more (project plan, stage 9Б): that
        # conversion already happens inside swscale when converting to
        # yuv420p for the encoder - doing it here too was pure duplicated
        # work on every frame.
        video_frame = VideoFrame.from_ndarray(frame_bgr, format="bgr24")
        video_frame.pts = pts
        video_frame.time_base = time_base
        return video_frame

    def _maybe_adjust_scale(self, now: float) -> None:
        if len(self._recent_intervals) < _SAMPLE_WINDOW:
            return
        avg_interval = sum(self._recent_intervals) / len(self._recent_intervals)

        if avg_interval > _OVERLOAD_INTERVAL and self._level < len(_RESOLUTION_LADDER) - 1:
            self._last_downgrade_from[self._level] = now
            self._level += 1
            self._recent_intervals.clear()
            logger.info(
                "Host falling behind target frame rate (avg %.0fms/frame) - "
                "downscaling video to %spx wide",
                avg_interval * 1000,
                _RESOLUTION_LADDER[self._level],
            )
        elif avg_interval < _RECOVER_INTERVAL and self._level > 0:
            target_level = self._level - 1
            last_left = self._last_downgrade_from.get(target_level)
            if last_left is None or now - last_left >= _UPGRADE_COOLDOWN:
                self._level = target_level
                self._recent_intervals.clear()
                if self._level == 0:
                    restored = "native resolution"
                else:
                    restored = f"{_RESOLUTION_LADDER[self._level]}px wide"
                logger.info(
                    "Host keeping up again (avg %.0fms/frame) - restoring %s",
                    avg_interval * 1000,
                    restored,
                )

    def stop(self) -> None:
        self._stopped = True
        super().stop()
        self._backend.close()
