"""Primary screen size lookup, shared by all injector implementations.

# TODO(mvp): single-monitor only. Assumes the primary monitor (mss index 1)
# is the same one being captured/streamed - not guaranteed on multi-monitor
# hosts.
"""

import mss


def get_primary_screen_size() -> tuple[int, int]:
    """Return (width, height) of the primary monitor in pixels.

    Uses ``mss`` rather than a platform-specific API (e.g.
    ``ctypes.windll.user32.GetSystemMetrics``) so both injector
    implementations share the exact same source of screen geometry that
    ``MssCapture``/``DxcamCapture`` already use for capture.
    """
    with mss.mss() as sct:
        monitor = sct.monitors[1]
        return monitor["width"], monitor["height"]
