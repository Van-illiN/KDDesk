"""Abstract screen capture backend interface."""

from abc import ABC, abstractmethod
from typing import NamedTuple

import numpy as np
import numpy.typing as npt


class CapturedFrame(NamedTuple):
    """One capture result (project plan, stage 9А).

    ``frame`` must be a **C-contiguous** BGR ``(H, W, 3)`` ``uint8``
    ndarray - not just BGR-shaped. ``app/webrtc/track.py``'s
    ``ScreenShareTrack.recv()`` (project plan, stage 9Б) hands it straight
    to ``av.VideoFrame.from_ndarray()`` with no ``cv2.cvtColor()`` call in
    between any more; that call used to produce a contiguous copy as an
    incidental side effect, so this is now a real contract, not a detail
    an implementation can shortcut. A non-contiguous array here (e.g. a
    channel-dropping slice like mss's BGRA->BGR) is a backend bug -
    ``np.ascontiguousarray()`` before returning is the fix, see
    ``MssCapture._capture_frame`` for why it's needed there and
    ``DxcamCapture._capture_frame`` for why it isn't on that path.

    ``is_duplicate=True`` means the screen hasn't changed since the last
    capture and ``frame`` is that same previous frame handed back again -
    not a fresh grab. Backends that can tell the difference cheaply
    (dxcam, via the Desktop Duplication API) report it accurately;
    backends that always take a fresh snapshot (mss) always report
    ``False``.
    """

    frame: npt.NDArray[np.uint8]
    is_duplicate: bool


class CaptureClosedError(RuntimeError):
    """Raised by :meth:`ScreenCaptureBackend.get_frame` once the backend has
    been closed (project plan, stage 8Б followup).

    A frame grab runs in a thread-pool executor (see
    ``app/webrtc/track.py``'s ``ScreenShareTrack.recv``), so an in-flight
    grab can still be running when ``close()`` is called from the event loop.
    Signalling that race with a specific exception lets it end
    *deterministically* - callers translate it into "the track ended", not a
    stray traceback - instead of the alternatives a naive backend falls into:
    a hot spin (see ``DxcamCapture`` for the concrete dxcam-0.3.0 hazard) or
    returning a stale/``None`` frame.
    """


class ScreenCaptureBackend(ABC):
    """Common interface for screen capture implementations.

    Concrete backends (dxcam, mss, ...) must be swappable without touching
    any code that consumes captured frames. Subclasses implement
    :meth:`_capture_frame` (one grab) and, if they hold resources,
    :meth:`_release`; :meth:`get_frame`/:meth:`close` here enforce the shared
    "closed backends grab nothing, deterministically" contract on top.
    """

    def __init__(self) -> None:
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def get_frame(self) -> CapturedFrame:
        """Return the latest captured frame as a C-contiguous BGR
        ``np.ndarray`` (H, W, 3) - see :class:`CapturedFrame`'s docstring
        for why contiguity is a real contract now, not incidental - plus
        whether it's the same frame as the previous call (project plan,
        stage 9А).

        Raises :class:`CaptureClosedError` if the backend is already closed,
        or becomes closed while a grab is in flight (see
        :meth:`_capture_frame`).
        """
        if self._closed:
            raise CaptureClosedError("screen capture backend is closed")
        return self._capture_frame()

    @abstractmethod
    def _capture_frame(self) -> CapturedFrame:
        """Perform one capture. Must return promptly and, if :meth:`close`
        races it, raise :class:`CaptureClosedError` rather than spinning or
        blocking forever."""
        raise NotImplementedError

    def close(self) -> None:
        """Release backend resources. Idempotent; after this, every
        :meth:`get_frame` raises :class:`CaptureClosedError`."""
        if self._closed:
            return
        self._closed = True
        self._release()

    def _release(self) -> None:
        """Release any resources held by the backend. Override if needed."""
        return None

    def __enter__(self) -> "ScreenCaptureBackend":
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()
