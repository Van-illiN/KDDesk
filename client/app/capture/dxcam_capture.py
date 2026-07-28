"""Windows-only, high-performance screen capture backend using dxcam."""

import time
from typing import Any

import numpy as np
import numpy.typing as npt

from app.capture.base import CaptureClosedError, ScreenCaptureBackend

# get_latest_frame() already blocks internally (~0.1s) while the camera is
# capturing, so this deadline is only a backstop for "camera stopped/stalled
# but close() wasn't called" - generous on purpose.
_FRAME_WAIT_DEADLINE = 2.0
_POLL_SLEEP = 0.005


class DxcamCapture(ScreenCaptureBackend):
    """Screen capture backend based on the Windows-only ``dxcam`` library.

    Preferred backend on Windows: uses the Desktop Duplication API and is
    significantly faster than mss. Import of ``dxcam`` is deferred to
    construction time so this module can be imported on any platform.
    """

    def __init__(self, output_idx: int = 0) -> None:
        super().__init__()
        import dxcam  # noqa: PLC0415 - deferred import, Windows-only dependency

        # output_color="BGR" keeps the return format consistent with
        # ScreenCaptureBackend.get_frame's documented BGR contract.
        self._camera: Any = dxcam.create(output_idx=output_idx, output_color="BGR")
        self._camera.start(target_fps=60)

    def _capture_frame(self) -> npt.NDArray[np.uint8]:
        # dxcam 0.3.0: get_latest_frame() blocks up to ~0.1s internally while
        # the camera is running, but returns None *immediately* once the
        # camera is stopped (stop() clears the ring buffer). A bare
        # `while frame is None: frame = get_latest_frame()` loop therefore
        # becomes a ~2M-iterations/sec hot spin the instant close() stops the
        # camera - pinning a CPU core and, because concurrent.futures' atexit
        # hook tries to join the worker thread stuck in it, hanging the whole
        # process on exit. Re-checking `closed` every iteration and bailing
        # with CaptureClosedError is what keeps a stop()-vs-grab race bounded.
        deadline = time.monotonic() + _FRAME_WAIT_DEADLINE
        while True:
            if self._closed:
                raise CaptureClosedError("dxcam backend closed mid-capture")
            frame = self._camera.get_latest_frame()
            if frame is not None:
                return np.asarray(frame, dtype=np.uint8)
            if time.monotonic() >= deadline:
                raise CaptureClosedError("dxcam produced no frame before the deadline")
            time.sleep(_POLL_SLEEP)

    def _release(self) -> None:
        self._camera.stop()
