"""Abstract screen capture backend interface."""

from abc import ABC, abstractmethod

import numpy as np
import numpy.typing as npt


class ScreenCaptureBackend(ABC):
    """Common interface for screen capture implementations.

    Concrete backends (dxcam, mss, ...) must be swappable without touching
    any code that consumes captured frames.
    """

    @abstractmethod
    def get_frame(self) -> npt.NDArray[np.uint8]:
        """Return the latest captured frame as a BGR ``np.ndarray`` (H, W, 3)."""
        raise NotImplementedError

    def close(self) -> None:
        """Release any resources held by the backend. Override if needed."""
        return None

    def __enter__(self) -> "ScreenCaptureBackend":
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()
