"""Thumbnail storage for outgoing connections (project plan, stage 8Е.3):
the last rendered frame of a session the *controller* initiated is saved as
a small JPEG under ``%LOCALAPPDATA%\\KDDesk\\thumbnails\\<device_id>.jpg``,
shown on the "Подключения" screen's outgoing tiles.

Uses ``cv2`` (already a project dependency - see ``client/app/webrtc/
track.py``) instead of adding Pillow: this project avoids new runtime
dependencies without justification (see CLAUDE.md), and cv2 alone is enough
for the resize+JPEG-encode this needs.

Incoming connections have no thumbnail - the host never sees the connecting
controller's screen, only the reverse - so there's no "incoming" variant of
any of this.

``directory`` on every function is the same testability convention as
``TrustStore``/``identity.py`` (``directory: Path | None = None``, real
callers never pass it, tests inject ``tmp_path``).
"""

import logging
from pathlib import Path
from typing import cast

import cv2
import numpy as np
import numpy.typing as npt

from app.paths import kddesk_data_dir

logger = logging.getLogger(__name__)

_THUMBNAIL_WIDTH = 320
_JPEG_QUALITY = 75


def _default_directory() -> Path:
    return kddesk_data_dir() / "thumbnails"


def thumbnail_path(device_id: str, directory: Path | None = None) -> Path:
    """Path a thumbnail for ``device_id`` would be at, whether or not it
    exists yet."""
    base = directory if directory is not None else _default_directory()
    return base / f"{device_id}.jpg"


def save_thumbnail(
    device_id: str, frame_rgb: npt.NDArray[np.uint8], directory: Path | None = None
) -> None:
    """Best-effort - a failed save must never take down the session
    teardown path it's called from (app/gui/main_window.py::
    _on_viewer_closed). Only downscales (real screen captures are almost
    always wider than 320px); a smaller source frame is saved as-is rather
    than upscaled for no quality benefit."""
    height, width = frame_rgb.shape[:2]
    if width > _THUMBNAIL_WIDTH:
        scale = _THUMBNAIL_WIDTH / width
        frame_rgb = cast(
            "npt.NDArray[np.uint8]",
            cv2.resize(
                frame_rgb,
                (_THUMBNAIL_WIDTH, int(height * scale)),
                interpolation=cv2.INTER_AREA,
            ),
        )
    frame_bgr = cv2.cvtColor(frame_rgb, cv2.COLOR_RGB2BGR)
    path = thumbnail_path(device_id, directory)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        ok = cv2.imwrite(str(path), frame_bgr, [cv2.IMWRITE_JPEG_QUALITY, _JPEG_QUALITY])
        if not ok:
            logger.warning("Failed to write thumbnail for %s.", device_id)
    except OSError:
        logger.warning("Failed to write thumbnail for %s.", device_id, exc_info=True)


def delete_thumbnail(device_id: str, directory: Path | None = None) -> None:
    """Removes the thumbnail file if present - this is someone else's
    screen, it shouldn't linger on disk once its history entry is gone
    (project plan, stage 8Е.3)."""
    path = thumbnail_path(device_id, directory)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("Failed to delete thumbnail for %s.", device_id, exc_info=True)


def load_thumbnail(device_id: str, directory: Path | None = None) -> npt.NDArray[np.uint8] | None:
    """Returns ``None`` (never raises) if the file is missing or
    unreadable/corrupt - the "Подключения" screen falls back to a
    placeholder icon either way, whichever the reason."""
    path = thumbnail_path(device_id, directory)
    if not path.exists():
        return None
    image = cv2.imread(str(path))
    if image is None:
        return None
    return cast("npt.NDArray[np.uint8]", cv2.cvtColor(image, cv2.COLOR_BGR2RGB))
