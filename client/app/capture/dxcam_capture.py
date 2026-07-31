"""Windows-only, high-performance screen capture backend using dxcam."""

import logging
import time
from typing import Any

import numpy as np
import numpy.typing as npt

from app.capture.base import CaptureClosedError, CapturedFrame, ScreenCaptureBackend

logger = logging.getLogger(__name__)

# How long to wait for the very first frame before falling back to an mss
# seed frame (project plan, stage 9А) - not a backstop for a stalled camera
# any more (grab(new_frame_only=True) never blocks), just how long a
# genuinely static desktop gets before we stop waiting for the Desktop
# Duplication API to report a change and take a snapshot another way.
_FRAME_WAIT_DEADLINE = 2.0
_POLL_SLEEP = 0.005


class DxcamCapture(ScreenCaptureBackend):
    """Screen capture backend based on the Windows-only ``dxcam`` library.

    Preferred backend on Windows: uses the Desktop Duplication API and is
    significantly faster than mss. Import of ``dxcam`` is deferred to
    construction time so this module can be imported on any platform.

    Project plan, stage 9А: no longer runs a background capture thread
    (``camera.start(target_fps=60)``) - that held a thread copying a full
    frame (~6.9 MB on 1920x1200) 60 times a second regardless of whether
    anything consumed them, plus an 8-frame ring buffer (~55 MB), for no
    benefit here (frames are pulled one at a time from ``recv()``, not
    streamed). Single-shot ``camera.grab(new_frame_only=True)`` instead:
    returns ``None`` immediately when the screen hasn't changed, instead of
    blocking - see :meth:`_capture_frame`.
    """

    def __init__(self, output_idx: int = 0) -> None:
        super().__init__()
        import dxcam  # noqa: PLC0415 - deferred import, Windows-only dependency

        self._output_idx = output_idx
        # output_color="BGR" keeps the return format consistent with
        # ScreenCaptureBackend.get_frame's documented BGR contract.
        self._camera: Any = dxcam.create(output_idx=output_idx, output_color="BGR")
        self._last_frame: npt.NDArray[np.uint8] | None = None

    # dxcam's grab() returns a freshly np.empty()-allocated (H, W, 3) array
    # written into in place by its own processor (dxcam's DXCamera._grab ->
    # _allocate_output_frame/_process_staging_frame_into) - always
    # C-contiguous, never a re-sliced view like mss's BGRA->BGR path (see
    # MssCapture._capture_frame). Confirmed empirically against the
    # installed dxcam build: grab()'d frame.flags["C_CONTIGUOUS"] is True,
    # strides (width*3, 3, 1). np.asarray(..., dtype=np.uint8) below is
    # therefore a no-op passthrough (already the right dtype), not a
    # contiguity fix - CapturedFrame's contract (app/capture/base.py)
    # still requires it explicitly, this comment just records why no
    # np.ascontiguousarray call is needed on this path.
    def _capture_frame(self) -> CapturedFrame:
        if self._last_frame is not None:
            frame = self._camera.grab(new_frame_only=True)
            if frame is None:
                return CapturedFrame(self._last_frame, is_duplicate=True)
            self._last_frame = np.asarray(frame, dtype=np.uint8)
            return CapturedFrame(self._last_frame, is_duplicate=False)

        # No frame captured yet in this backend's lifetime - grab() only
        # ever returns a frame once the screen has changed at least once
        # since this DXCamera was created, so a genuinely static desktop
        # (project plan, stage 9 - the main scenario this whole stage
        # exists for) can leave this waiting forever without a bound. The
        # race against close() during this wait is the same one
        # CaptureClosedError exists for throughout this class: a grab runs
        # in a thread-pool executor (app/webrtc/track.py's
        # ScreenShareTrack.recv), so close() can flip self._closed while
        # this loop is still spinning.
        deadline = time.monotonic() + _FRAME_WAIT_DEADLINE
        while True:
            if self._closed:
                raise CaptureClosedError("dxcam backend closed mid-capture")
            frame = self._camera.grab(new_frame_only=True)
            if frame is not None:
                self._last_frame = np.asarray(frame, dtype=np.uint8)
                return CapturedFrame(self._last_frame, is_duplicate=False)
            if time.monotonic() >= deadline:
                break
            time.sleep(_POLL_SLEEP)

        return self._seed_frame_via_mss()

    def _seed_frame_via_mss(self) -> CapturedFrame:
        # dxcam never reported a screen change within the deadline - take
        # one snapshot through mss as a seed frame instead of failing the
        # session outright (project plan, stage 9А: a static desktop at
        # connect time is the primary scenario this stage targets, not an
        # edge case). Only safe when output_idx == 0: MssCapture's default
        # monitor_index=1 is mss's primary-monitor convention, which lines
        # up with dxcam's own "output_idx=None picks the primary output"
        # default - but that's not guaranteed to be the same physical
        # monitor for any other output_idx, and a mismatched seed
        # resolution would break both the 9Б downscale ladder and the
        # first VP8 encode (sized off the first frame).
        if self._output_idx != 0:
            raise CaptureClosedError(
                "dxcam produced no frame before the deadline "
                f"(output_idx={self._output_idx}, no mss fallback for non-primary outputs)"
            )
        from app.capture.mss_capture import MssCapture  # noqa: PLC0415 - deferred, seed-only

        logger.warning(
            "dxcam produced no frame within %.1fs (likely a static desktop) - "
            "taking a seed frame via mss instead",
            _FRAME_WAIT_DEADLINE,
        )
        try:
            with MssCapture() as seed:
                frame, _ = seed.get_frame()
        except Exception as exc:
            raise CaptureClosedError(
                "dxcam produced no frame and the mss seed also failed"
            ) from exc
        self._last_frame = frame
        return CapturedFrame(frame, is_duplicate=False)

    def _release(self) -> None:
        # start() is never called any more, so there's no capture thread to
        # stop - release() tears down the duplicator/stage surface that
        # dxcam.create() acquired up front, which is the actual resource
        # this needs to give back.
        self._camera.release()
