"""Tests for DxcamCapture (project plan, stage 9А) against a fake ``dxcam``
module - no real Desktop Duplication API/GPU access needed. ``dxcam`` is a
Windows-only dependency imported lazily inside ``DxcamCapture.__init__``, so
injecting a fake module into ``sys.modules`` before construction is enough;
nothing here needs to run on Windows.
"""

import sys
import types
from collections.abc import Iterator
from typing import Any

import numpy as np
import pytest

from app.capture import dxcam_capture as dxcam_capture_module
from app.capture.base import CaptureClosedError
from app.capture.dxcam_capture import DxcamCapture
from app.capture.mss_capture import MssCapture


class FakeCamera:
    def __init__(self, frames: list[Any]) -> None:
        # Each element is popped in order on every grab() call; ``None``
        # simulates "no new frame".
        self._frames = list(frames)
        self.released = False

    def grab(self, new_frame_only: bool = True) -> Any:
        if not self._frames:
            return None
        return self._frames.pop(0)

    def release(self) -> None:
        self.released = True


@pytest.fixture
def fake_dxcam_module(monkeypatch: pytest.MonkeyPatch) -> Iterator[types.SimpleNamespace]:
    state = types.SimpleNamespace(camera=None)

    def create(output_idx: int = 0, output_color: str = "BGR") -> FakeCamera:
        assert state.camera is not None, "test must set fake_dxcam_module.camera before creating"
        return state.camera

    fake_module = types.ModuleType("dxcam")
    fake_module.create = create  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dxcam", fake_module)
    monkeypatch.setattr(dxcam_capture_module, "_FRAME_WAIT_DEADLINE", 0.05)
    monkeypatch.setattr(dxcam_capture_module, "_POLL_SLEEP", 0.001)
    yield state


def _frame(value: int = 1, size: tuple[int, int] = (4, 4)) -> np.ndarray:
    return np.full((*size, 3), value, dtype=np.uint8)


def test_duplicate_returns_last_frame_instantly(fake_dxcam_module: types.SimpleNamespace) -> None:
    first = _frame(1)
    fake_dxcam_module.camera = FakeCamera([first, None, None])
    backend = DxcamCapture()

    frame1, dup1 = backend.get_frame()
    assert dup1 is False
    assert np.array_equal(frame1, first)
    assert frame1.flags["C_CONTIGUOUS"] is True

    frame2, dup2 = backend.get_frame()
    assert dup2 is True
    assert np.array_equal(frame2, first)
    assert frame2.flags["C_CONTIGUOUS"] is True


def test_first_call_blocks_until_deadline_then_raises_without_mss(
    fake_dxcam_module: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_dxcam_module.camera = FakeCamera([])  # never returns a frame
    backend = DxcamCapture(output_idx=1)  # not primary - no mss fallback

    with pytest.raises(CaptureClosedError):
        backend.get_frame()


def test_first_call_seeds_via_mss_when_dxcam_produces_nothing(
    fake_dxcam_module: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_dxcam_module.camera = FakeCamera([])  # dxcam never reports a change
    seed_frame = _frame(9)

    class FakeMss:
        def __enter__(self) -> "FakeMss":
            return self

        def __exit__(self, *exc_info: object) -> None:
            return None

        def get_frame(self) -> tuple[np.ndarray, bool]:
            return seed_frame, False

    monkeypatch.setattr("app.capture.mss_capture.MssCapture", FakeMss)
    backend = DxcamCapture(output_idx=0)

    frame, is_duplicate = backend.get_frame()
    assert is_duplicate is False
    assert np.array_equal(frame, seed_frame)


def test_seed_frame_via_real_mss_capture_is_contiguous(
    fake_dxcam_module: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unlike test_first_call_seeds_via_mss_when_dxcam_produces_nothing
    # (which stubs out MssCapture entirely), this goes through the real
    # MssCapture._capture_frame - only mss.mss() itself is faked - so it
    # actually exercises the np.ascontiguousarray fix on the seed-frame
    # path, not just DxcamCapture's own passthrough.
    fake_dxcam_module.camera = FakeCamera([])

    bgra = np.arange(4 * 4 * 4, dtype=np.uint8).reshape(4, 4, 4)

    class _FakeSct:
        monitors = [{}, {"left": 0, "top": 0, "width": 4, "height": 4}]

        def grab(self, monitor: object) -> np.ndarray:
            return bgra

        def close(self) -> None:
            pass

    monkeypatch.setattr("app.capture.mss_capture.mss.mss", lambda: _FakeSct())
    backend = DxcamCapture(output_idx=0)

    frame, is_duplicate = backend.get_frame()

    assert is_duplicate is False
    assert frame.flags["C_CONTIGUOUS"] is True
    assert np.array_equal(frame, bgra[:, :, :3])


def test_first_call_raises_when_mss_seed_also_fails(
    fake_dxcam_module: types.SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_dxcam_module.camera = FakeCamera([])

    class FailingMss:
        def __enter__(self) -> "FailingMss":
            raise RuntimeError("no display available")

        def __exit__(self, *exc_info: object) -> None:
            return None

    monkeypatch.setattr("app.capture.mss_capture.MssCapture", FailingMss)
    backend = DxcamCapture(output_idx=0)

    with pytest.raises(CaptureClosedError):
        backend.get_frame()


def test_close_during_first_frame_wait_raises_closed_error(
    fake_dxcam_module: types.SimpleNamespace,
) -> None:
    fake_dxcam_module.camera = FakeCamera([])
    backend = DxcamCapture()
    backend.close()

    with pytest.raises(CaptureClosedError):
        backend.get_frame()


def test_release_calls_camera_release(fake_dxcam_module: types.SimpleNamespace) -> None:
    camera = FakeCamera([_frame()])
    fake_dxcam_module.camera = camera
    backend = DxcamCapture()
    backend.get_frame()
    backend.close()
    assert camera.released is True


def test_mss_capture_is_importable_marker() -> None:
    # Sanity check that the deferred-import path used by the seed-frame
    # fallback resolves to the real class (import error would otherwise
    # only surface inside the mocked test above).
    assert MssCapture.__name__ == "MssCapture"
