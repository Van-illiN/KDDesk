"""Tests for client/app/thumbnails.py (project plan, stage 8Е.3).

All tests inject ``directory=tmp_path`` - never the real %LOCALAPPDATA%.
"""

from pathlib import Path

import numpy as np

from app.thumbnails import delete_thumbnail, load_thumbnail, save_thumbnail, thumbnail_path


def test_save_then_load_roundtrip(tmp_path: Path) -> None:
    frame = np.full((50, 100, 3), 128, dtype=np.uint8)

    save_thumbnail("device-1", frame, tmp_path)

    assert thumbnail_path("device-1", tmp_path).exists()
    loaded = load_thumbnail("device-1", tmp_path)
    assert loaded is not None
    # Source is narrower than the 320px threshold - saved as-is, no resize.
    assert loaded.shape[:2] == (50, 100)


def test_save_downscales_a_wide_frame(tmp_path: Path) -> None:
    frame = np.full((200, 800, 3), 200, dtype=np.uint8)

    save_thumbnail("device-1", frame, tmp_path)

    loaded = load_thumbnail("device-1", tmp_path)
    assert loaded is not None
    assert loaded.shape[1] == 320


def test_load_missing_thumbnail_returns_none(tmp_path: Path) -> None:
    assert load_thumbnail("no-such-device", tmp_path) is None


def test_load_corrupt_thumbnail_returns_none(tmp_path: Path) -> None:
    path = thumbnail_path("device-1", tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not a jpeg")

    assert load_thumbnail("device-1", tmp_path) is None


def test_delete_thumbnail_removes_the_file(tmp_path: Path) -> None:
    frame = np.zeros((10, 10, 3), dtype=np.uint8)
    save_thumbnail("device-1", frame, tmp_path)
    assert thumbnail_path("device-1", tmp_path).exists()

    delete_thumbnail("device-1", tmp_path)

    assert not thumbnail_path("device-1", tmp_path).exists()


def test_delete_missing_thumbnail_is_a_noop(tmp_path: Path) -> None:
    delete_thumbnail("no-such-device", tmp_path)  # must not raise
