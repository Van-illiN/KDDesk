"""Automatic screen capture backend selection."""

import importlib.util
import sys

from app.capture.base import ScreenCaptureBackend


def create_capture_backend() -> ScreenCaptureBackend:
    """Pick the best available backend for the current platform.

    Prefers dxcam on Windows when the package is installed, falling back to
    the cross-platform mss backend everywhere else (or if dxcam is missing).
    """
    if sys.platform == "win32" and importlib.util.find_spec("dxcam") is not None:
        from app.capture.dxcam_capture import DxcamCapture

        return DxcamCapture()

    from app.capture.mss_capture import MssCapture

    return MssCapture()
