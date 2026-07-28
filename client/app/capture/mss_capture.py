"""Cross-platform screen capture backend using mss."""

import mss
import numpy as np
import numpy.typing as npt

from app.capture.base import ScreenCaptureBackend


class MssCapture(ScreenCaptureBackend):
    """Screen capture backend based on the cross-platform ``mss`` library.

    Used as the fallback backend on non-Windows platforms or when a faster,
    platform-specific backend (e.g. dxcam) is unavailable.
    """

    def __init__(self, monitor_index: int = 1) -> None:
        super().__init__()
        self._sct = mss.mss()
        monitors = self._sct.monitors
        if monitor_index >= len(monitors):
            monitor_index = 1
        self._monitor = monitors[monitor_index]

    def _capture_frame(self) -> npt.NDArray[np.uint8]:
        # mss.grab() is a single, prompt, blocking call - there's no
        # equivalent of dxcam's post-stop spin to guard against here. The
        # shared "get_frame() after close() raises CaptureClosedError"
        # contract is enforced by ScreenCaptureBackend.get_frame's own
        # closed-check before this ever runs.
        shot = self._sct.grab(self._monitor)
        # mss returns BGRA; drop the alpha channel to get BGR.
        frame: npt.NDArray[np.uint8] = np.asarray(shot, dtype=np.uint8)[:, :, :3]
        return frame

    def _release(self) -> None:
        self._sct.close()
