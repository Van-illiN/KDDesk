"""Cross-platform screen capture backend using mss."""

import mss
import numpy as np
import numpy.typing as npt

from app.capture.base import CapturedFrame, ScreenCaptureBackend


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

    def _capture_frame(self) -> CapturedFrame:
        # mss.grab() is a single, prompt, blocking call - there's no
        # equivalent of dxcam's post-stop spin to guard against here. The
        # shared "get_frame() after close() raises CaptureClosedError"
        # contract is enforced by ScreenCaptureBackend.get_frame's own
        # closed-check before this ever runs.
        shot = self._sct.grab(self._monitor)
        # mss returns BGRA; drop the alpha channel to get BGR. The slice
        # is NOT C-contiguous - it's a view into the (H, W, 4) buffer with
        # the last axis truncated to 3, so consecutive pixels are still
        # spaced 4 bytes apart in memory (the dropped alpha byte leaves a
        # gap). That used to be harmless because cv2.cvtColor(BGR2RGB)
        # consumed it and produced a fresh contiguous array as a side
        # effect; project plan stage 9Б removed that call and now hands
        # this straight to VideoFrame.from_ndarray(), which assumes
        # contiguous memory (see CapturedFrame's contract in
        # app/capture/base.py) - np.ascontiguousarray makes the copy
        # explicit instead of relying on a side effect that no longer
        # exists.
        frame: npt.NDArray[np.uint8] = np.ascontiguousarray(
            np.asarray(shot, dtype=np.uint8)[:, :, :3]
        )
        # mss always takes a fresh snapshot - no cheap way to tell it
        # apart from the previous one (project plan, stage 9А), and
        # pixel-diffing would cost more than it'd save.
        return CapturedFrame(frame, is_duplicate=False)

    def _release(self) -> None:
        self._sct.close()
