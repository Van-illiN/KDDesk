"""Windows-only, high-performance screen capture backend using dxcam."""

from typing import Any

import numpy as np
import numpy.typing as npt

from app.capture.base import ScreenCaptureBackend


class DxcamCapture(ScreenCaptureBackend):
    """Screen capture backend based on the Windows-only ``dxcam`` library.

    Preferred backend on Windows: uses the Desktop Duplication API and is
    significantly faster than mss. Import of ``dxcam`` is deferred to
    construction time so this module can be imported on any platform.
    """

    def __init__(self, output_idx: int = 0) -> None:
        import dxcam  # noqa: PLC0415 - deferred import, Windows-only dependency

        # output_color="BGR" keeps the return format consistent with
        # ScreenCaptureBackend.get_frame's documented BGR contract.
        self._camera: Any = dxcam.create(output_idx=output_idx, output_color="BGR")
        self._camera.start(target_fps=60)

    def get_frame(self) -> npt.NDArray[np.uint8]:
        frame = None
        while frame is None:
            frame = self._camera.get_latest_frame()
        result: npt.NDArray[np.uint8] = np.asarray(frame, dtype=np.uint8)
        return result

    def close(self) -> None:
        self._camera.stop()
