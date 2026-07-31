"""Tests for app/webrtc/codec_tuning.py (project plan, stage 9В).

Two different kinds of check live here, deliberately kept apart:

- Behavioural tests that exercise the actual patch mechanism against the
  installed aiortc/av/libvpx - these are what the module itself relies on
  at runtime (``apply_codec_tuning()``'s self-test), and they run
  identically in dev and in a frozen build.
- A dev-only ``inspect.getsource`` upstream-drift tripwire, explicitly
  NOT used by the module at runtime (``inspect.getsource`` raises
  ``OSError`` against a PyInstaller-frozen build with no bundled .py
  sources) - it only warns a developer running pytest from source that
  aiortc's own encode() implementation moved out from under the
  hand-copied creation block in _configure_tuned_codec.
"""

import inspect

import av
import pytest
from aiortc.codecs import vpx
from aiortc.mediastreams import VIDEO_TIME_BASE

from app.webrtc import codec_tuning


@pytest.fixture(autouse=True)
def _reset_patch_state() -> None:
    # Each test decides for itself whether to patch - don't let one test's
    # applied patch leak into the next via the module-level _patched flag
    # or the class-level Vp8Encoder.encode assignment.
    original_encode = vpx.Vp8Encoder.encode
    original_max_bitrate = vpx.MAX_BITRATE
    original_min_bitrate = vpx.MIN_BITRATE
    yield
    vpx.Vp8Encoder.encode = original_encode
    vpx.MAX_BITRATE = original_max_bitrate
    vpx.MIN_BITRATE = original_min_bitrate
    codec_tuning._patched = False


def _make_frame(width: int = 320, height: int = 240) -> av.VideoFrame:
    frame = av.VideoFrame(width=width, height=height, format="yuv420p")
    frame.pts = 0
    frame.time_base = VIDEO_TIME_BASE
    return frame


def test_bitrate_constants_exist_and_are_ints() -> None:
    assert isinstance(vpx.MAX_BITRATE, int)
    assert isinstance(vpx.MIN_BITRATE, int)
    assert isinstance(vpx.DEFAULT_BITRATE, int)


def test_apply_codec_tuning_patches_encode() -> None:
    assert vpx.Vp8Encoder.encode is not codec_tuning._tuned_encode

    codec_tuning.apply_codec_tuning()

    assert vpx.Vp8Encoder.encode is codec_tuning._tuned_encode
    assert codec_tuning._patched is True


def test_apply_codec_tuning_is_idempotent() -> None:
    codec_tuning.apply_codec_tuning()
    patched_fn = vpx.Vp8Encoder.encode

    codec_tuning.apply_codec_tuning()

    assert vpx.Vp8Encoder.encode is patched_fn


def test_patched_encoder_real_encode_applies_tuned_settings() -> None:
    """The mandatory real-encoding test: creates a Vp8Encoder *after* the
    patch is applied, runs a genuine libvpx encode through the patched
    ``vpx.Vp8Encoder.encode`` (called the normal way, through an
    instance - not by calling ``_tuned_encode``/``_configure_tuned_codec``
    directly), and checks both that encoding actually produced output and
    that the tuned settings landed on the resulting codec context. This is
    what would catch a regression in how ``_tuned_encode`` delegates to
    the original method - a source-text check alone wouldn't."""
    codec_tuning.apply_codec_tuning()

    encoder = vpx.Vp8Encoder()
    frame = _make_frame()

    payloads, _timestamp = encoder.encode(frame)

    assert payloads
    assert encoder.codec is not None
    assert encoder.codec.qmax == codec_tuning.QMAX


def test_self_test_failure_leaves_encoder_unpatched(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_configure(encoder: object, frame: object) -> None:
        raise RuntimeError("simulated drift")

    monkeypatch.setattr(codec_tuning, "_configure_tuned_codec", failing_configure)
    original_encode = vpx.Vp8Encoder.encode

    codec_tuning.apply_codec_tuning()

    assert vpx.Vp8Encoder.encode is original_encode
    assert codec_tuning._patched is False


def test_self_test_clean_failure_also_leaves_encoder_unpatched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Distinct from the exception case above: _self_test() can also fail
    # by returning False without raising (e.g. a mismatched qmax) - both
    # paths must equally refuse to patch.
    monkeypatch.setattr(codec_tuning, "_self_test", lambda: False)
    original_encode = vpx.Vp8Encoder.encode

    codec_tuning.apply_codec_tuning()

    assert vpx.Vp8Encoder.encode is original_encode
    assert codec_tuning._patched is False


def test_bitrate_drift_recreates_codec_and_keeps_tuned_qmax() -> None:
    """The invalidation condition (_should_recreate_codec) recreates the
    codec context when target_bitrate drifts by more than 10% - this
    checks the new context still gets our QMAX, not aiortc's default 56
    (i.e. that a mid-session bitrate change, e.g. via REMB, doesn't quietly
    revert the tuning)."""
    codec_tuning.apply_codec_tuning()

    encoder = vpx.Vp8Encoder()
    frame = _make_frame()
    encoder.encode(frame)
    assert encoder.codec is not None
    first_codec = encoder.codec
    assert first_codec.qmax == codec_tuning.QMAX

    encoder.target_bitrate = first_codec.bit_rate * 2  # > 10% drift
    encoder.encode(frame)

    assert encoder.codec is not None
    assert encoder.codec is not first_codec  # context was actually recreated
    assert encoder.codec.qmax == codec_tuning.QMAX


def test_should_recreate_codec_matches_upstream_condition() -> None:
    codec_tuning.apply_codec_tuning()
    encoder = vpx.Vp8Encoder()
    frame = _make_frame()
    encoder.encode(frame)
    assert encoder.codec is not None

    # Same size, negligible bitrate change - no recreation needed.
    assert codec_tuning._should_recreate_codec(encoder, frame) is False

    # Size change - must recreate.
    bigger_frame = _make_frame(width=640, height=480)
    assert codec_tuning._should_recreate_codec(encoder, bigger_frame) is True

    # No codec yet - nothing to recreate.
    fresh_encoder = vpx.Vp8Encoder()
    assert codec_tuning._should_recreate_codec(fresh_encoder, frame) is False


def test_tuned_encode_warns_once_if_qmax_drifts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Project plan, stage 9В followup: if something downstream of
    _configure_tuned_codec ever overwrites codec.qmax before/via the
    original encode(), _tuned_encode should notice and warn - once per
    encoder instance, not once per frame."""
    encoder = vpx.Vp8Encoder()
    frame = _make_frame()

    def drifting_original_encode(
        self: "vpx.Vp8Encoder", frame: object, force_keyframe: bool = False
    ) -> tuple[list[bytes], int]:
        assert self.codec is not None
        self.codec.qmax = 56  # simulate the tuning being overwritten
        return [], 0

    monkeypatch.setattr(codec_tuning, "_original_encode", drifting_original_encode)
    warnings: list[str] = []

    def fake_warning(msg: str, *args: object) -> None:
        warnings.append(msg % args)

    monkeypatch.setattr(codec_tuning.logger, "warning", fake_warning)

    codec_tuning._tuned_encode(encoder, frame)
    codec_tuning._tuned_encode(encoder, frame)

    assert len(warnings) == 1
    assert "qmax drifted" in warnings[0]


def test_set_bitrate_ceiling_relay_vs_p2p() -> None:
    codec_tuning.set_bitrate_ceiling(is_relay=True)
    assert vpx.MAX_BITRATE == codec_tuning.BITRATE_CEILING_RELAY

    codec_tuning.set_bitrate_ceiling(is_relay=False)
    assert vpx.MAX_BITRATE == codec_tuning.BITRATE_CEILING_P2P


class _FakeCandidate:
    def __init__(self, type_: str) -> None:
        self.type = type_


class _FakePair:
    def __init__(self, local_type: str, remote_type: str) -> None:
        self.local_candidate = _FakeCandidate(local_type)
        self.remote_candidate = _FakeCandidate(remote_type)


def _fake_pc(nominated: dict[int, _FakePair]) -> object:
    class _Connection:
        _nominated = nominated

    class _IceTransport:
        _connection = _Connection()

    class _DtlsTransport:
        transport = _IceTransport()

    class _Sctp:
        transport = _DtlsTransport()

    class _Pc:
        sctp = _Sctp()

    return _Pc()


def test_log_and_get_pair_type_detects_relay() -> None:
    pc = _fake_pc({1: _FakePair("host", "relay")})
    assert codec_tuning.log_and_get_pair_type(pc) is True  # type: ignore[arg-type]


def test_log_and_get_pair_type_detects_p2p() -> None:
    pc = _fake_pc({1: _FakePair("host", "srflx")})
    assert codec_tuning.log_and_get_pair_type(pc) is False  # type: ignore[arg-type]


def test_log_and_get_pair_type_falls_back_to_relay_when_attribute_chain_broken() -> None:
    class _BrokenPc:
        sctp = None

    assert codec_tuning.log_and_get_pair_type(_BrokenPc()) is True  # type: ignore[arg-type]


def test_upstream_encode_source_still_matches_assumptions() -> None:
    """Dev-only tripwire (see module docstring): if any of these literals
    disappear from aiortc's actual Vp8Encoder.encode source, the hand-copied
    creation block in _configure_tuned_codec has silently drifted from what
    it's supposed to be overriding and needs a human look, even though the
    patch mechanism itself doesn't depend on this text at runtime."""
    try:
        source = inspect.getsource(vpx.Vp8Encoder.encode)
    except OSError:
        pytest.skip("no source available for aiortc.codecs.vpx.Vp8Encoder.encode (frozen build?)")

    for anchor in (
        "if self.codec is None:",
        "frame.width != self.codec.width",
        "0.1",
        '"cpu-used": "-6"',
        '"noise-sensitivity": "4"',
        '"static-thresh": "1"',
        "self.codec.qmax = 56",
    ):
        assert anchor in source, f"aiortc's Vp8Encoder.encode no longer contains {anchor!r}"
