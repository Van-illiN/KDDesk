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
        self._sct = mss.mss()
        monitors = self._sct.monitors
        if monitor_index >= len(monitors):
            monitor_index = 1
        self._monitor = monitors[monitor_index]

    def get_frame(self) -> npt.NDArray[np.uint8]:
        shot = self._sct.grab(self._monitor)
        # mss returns BGRA; drop the alpha channel to get BGR.
        frame: npt.NDArray[np.uint8] = np.asarray(shot, dtype=np.uint8)[:, :, :3]
        return frame

    def close(self) -> None:
        self._sct.close()
