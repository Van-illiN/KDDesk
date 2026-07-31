"""Tests for MssCapture (project plan, stage 9Б followup): the BGRA->BGR
slice must come back C-contiguous now that the cv2.cvtColor() call that
used to produce a contiguous copy as a side effect is gone (see
app/capture/base.py's CapturedFrame contract). No real screen access -
``mss.mss()`` is monkeypatched.
"""

import numpy as np
import pytest

from app.capture.mss_capture import MssCapture


class _FakeShot:
    """Stands in for mss.base.ScreenShot - just needs to be
    np.asarray()-able as a (H, W, 4) BGRA buffer, same as the real one."""

    def __init__(self, data: np.ndarray) -> None:
        self._data = data

    def __array__(self, dtype: object = None) -> np.ndarray:
        return self._data if dtype is None else self._data.astype(dtype)


class _FakeSct:
    def __init__(self, data: np.ndarray) -> None:
        self.monitors = [{}, {"left": 0, "top": 0, "width": data.shape[1], "height": data.shape[0]}]
        self._data = data
        self.closed = False

    def grab(self, monitor: object) -> _FakeShot:
        return _FakeShot(self._data)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_mss(monkeypatch: pytest.MonkeyPatch) -> _FakeSct:
    # A real BGRA screenshot buffer, deliberately not all-zero so a
    # channel mixup (e.g. keeping alpha instead of dropping it) would show
    # up as a shape/value mismatch rather than passing by accident.
    data = np.arange(4 * 4 * 4, dtype=np.uint8).reshape(4, 4, 4)
    fake = _FakeSct(data)
    monkeypatch.setattr("app.capture.mss_capture.mss.mss", lambda: fake)
    return fake


def test_capture_frame_is_contiguous(fake_mss: _FakeSct) -> None:
    backend = MssCapture()
    frame, is_duplicate = backend.get_frame()

    assert frame.flags["C_CONTIGUOUS"] is True
    assert is_duplicate is False
    assert frame.shape == (4, 4, 3)


def test_capture_frame_drops_alpha_not_another_channel(fake_mss: _FakeSct) -> None:
    backend = MssCapture()
    frame, _ = backend.get_frame()

    # BGRA source: channel 3 (alpha) must be the one dropped, not B/G/R.
    expected_bgr = fake_mss._data[:, :, :3]
    assert np.array_equal(frame, expected_bgr)


def test_release_closes_sct(fake_mss: _FakeSct) -> None:
    backend = MssCapture()
    backend.close()
    assert fake_mss.closed is True
