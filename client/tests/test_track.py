"""Tests for ScreenShareTrack (project plan, stage 9Б): the downscale
ladder's hysteresis, duplicate frames being excluded from the timing
stats, and next_timestamp()'s pts honestly reflecting elapsed time. No
real screen capture or WebRTC negotiation involved.
"""

import asyncio
import time

import numpy as np
import pytest

from app.capture.base import CapturedFrame, ScreenCaptureBackend
from app.webrtc.track import (
    _OVERLOAD_INTERVAL,
    _RECOVER_INTERVAL,
    _SAMPLE_WINDOW,
    _UPGRADE_COOLDOWN,
    ScreenShareTrack,
)


class _FakeBackend(ScreenCaptureBackend):
    """Hands back a fixed small frame; ``recv()`` driven tests advance the
    fake clock themselves before calling in, so this doesn't need to know
    about timing at all."""

    def __init__(self) -> None:
        super().__init__()
        self._frame = np.zeros((4, 4, 3), dtype=np.uint8)

    def _capture_frame(self) -> CapturedFrame:
        return CapturedFrame(self._frame, is_duplicate=False)


def _make_track() -> ScreenShareTrack:
    track = ScreenShareTrack(backend=_FakeBackend())
    track.verified = True
    return track


# --- Downscale ladder hysteresis (direct, no asyncio needed) --------------


def test_ladder_steps_down_immediately_on_overload() -> None:
    track = _make_track()
    track._recent_intervals.extend([_OVERLOAD_INTERVAL + 0.01] * _SAMPLE_WINDOW)

    track._maybe_adjust_scale(now=100.0)

    assert track._level == 1
    assert track._last_downgrade_from[0] == 100.0


def test_ladder_steps_down_again_immediately_without_cooldown() -> None:
    track = _make_track()
    track._level = 1
    track._last_downgrade_from[0] = 100.0
    track._recent_intervals.extend([_OVERLOAD_INTERVAL + 0.01] * _SAMPLE_WINDOW)

    # No artificial delay required to step down again - only stepping up is
    # cooled down (project plan, stage 9Б).
    track._maybe_adjust_scale(now=100.1)

    assert track._level == 2


def test_ladder_never_steps_below_floor() -> None:
    track = _make_track()
    track._level = 2  # already at the 1280px floor
    track._recent_intervals.extend([_OVERLOAD_INTERVAL + 0.01] * _SAMPLE_WINDOW)

    track._maybe_adjust_scale(now=100.0)

    assert track._level == 2


def test_ladder_upgrade_blocked_before_cooldown_elapsed() -> None:
    track = _make_track()
    track._level = 1
    track._last_downgrade_from[0] = 100.0
    track._recent_intervals.extend([_RECOVER_INTERVAL - 0.01] * _SAMPLE_WINDOW)

    track._maybe_adjust_scale(now=100.0 + _UPGRADE_COOLDOWN - 1.0)

    assert track._level == 1


def test_ladder_upgrade_allowed_after_cooldown_elapsed() -> None:
    track = _make_track()
    track._level = 1
    track._last_downgrade_from[0] = 100.0
    track._recent_intervals.extend([_RECOVER_INTERVAL - 0.01] * _SAMPLE_WINDOW)

    track._maybe_adjust_scale(now=100.0 + _UPGRADE_COOLDOWN)

    assert track._level == 0


def test_ladder_upgrade_without_prior_downgrade_is_immediate() -> None:
    # A level that was never stepped down from (e.g. fresh track that
    # somehow started scaled, or a level below the one we're recovering
    # from) has no cooldown to wait out.
    track = _make_track()
    track._level = 1
    track._recent_intervals.extend([_RECOVER_INTERVAL - 0.01] * _SAMPLE_WINDOW)

    track._maybe_adjust_scale(now=0.0)

    assert track._level == 0


def test_ladder_ignores_short_windows() -> None:
    track = _make_track()
    track._recent_intervals.extend([_OVERLOAD_INTERVAL + 0.01] * (_SAMPLE_WINDOW - 1))

    track._maybe_adjust_scale(now=100.0)

    assert track._level == 0


# --- recv(): duplicates excluded from stats, monotonic honest pts ---------


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    async def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.advance(seconds)


async def _recv_n(
    track: ScreenShareTrack, clock: _FakeClock, frames: list[CapturedFrame]
) -> list[int]:
    pts_values = []
    for captured in frames:
        track._backend._capture_frame = lambda c=captured: c  # type: ignore[method-assign]
        video_frame = await track.recv()
        pts_values.append(video_frame.pts)
    return pts_values


def test_duplicates_excluded_from_interval_stats(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)

    track = _make_track()
    frame = CapturedFrame(np.zeros((4, 4, 3), dtype=np.uint8), is_duplicate=False)
    duplicate = CapturedFrame(frame.frame, is_duplicate=True)

    asyncio.run(_recv_n(track, clock, [frame]))
    assert len(track._recent_intervals) == 0  # nothing to compare against yet

    asyncio.run(_recv_n(track, clock, [duplicate, duplicate, duplicate]))
    # Duplicates never add a sample, no matter how many go by.
    assert len(track._recent_intervals) == 0

    asyncio.run(_recv_n(track, clock, [frame]))
    # The one real frame after the duplicates adds exactly one sample.
    assert len(track._recent_intervals) == 1


def test_pts_is_monotonic_and_reflects_real_elapsed_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _FakeClock()
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)

    track = _make_track()
    frame = CapturedFrame(np.zeros((4, 4, 3), dtype=np.uint8), is_duplicate=False)

    async def run() -> list[int]:
        pts1_frame = await track.recv()
        clock.advance(0.245)  # simulate a slow frame between recv() calls
        pts2_frame = await track.recv()
        return [pts1_frame.pts, pts2_frame.pts]

    track._backend._capture_frame = lambda: frame  # type: ignore[method-assign]
    pts_values = asyncio.run(run())

    assert pts_values[1] > pts_values[0]
    # ~0.245s at VIDEO_CLOCK_RATE=90000 -> ~22050 ticks; the fixed-step
    # aiortc default would only have advanced ~3000 ticks for this call.
    assert pts_values[1] - pts_values[0] > 15000
