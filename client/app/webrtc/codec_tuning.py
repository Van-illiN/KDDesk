"""Monkey-patches to aiortc's VP8 encoder defaults and bitrate ceiling,
plus best-effort logging of which ICE candidate pair type (P2P vs relay)
a session ended up using (project plan, stage 9В).

TODO(production): everything in this module reaches past aiortc's public
API - either overriding module-level constants aiortc itself never
exposes as configurable, or reading a private attribute two aioice
internals deep to tell P2P and relay paths apart (``getStats()`` in the
pinned aiortc version doesn't expose ICE pair stats at all). None of this
is sanctioned upstream. ``client/pyproject.toml`` pins ``aiortc``/``aioice``
to exact versions specifically because of this - an unpinned upgrade could
silently stop applying (or worse, half-apply) any of it. Two independent
safety nets exist: ``apply_codec_tuning()`` runs a real encode as a
self-test before committing to the patch (falls back to aiortc's own
defaults if it fails - degraded quality, not a broken session), and
``client/tests/test_codec_tuning.py`` fails loudly in dev if the pieces
this module depends on drift from what's assumed here.
"""

import logging
import multiprocessing
import time
import weakref
from typing import TYPE_CHECKING, Any, cast

import av
from aiortc.codecs import vpx
from aiortc.codecs.vpx import number_of_threads
from aiortc.mediastreams import VIDEO_TIME_BASE

if TYPE_CHECKING:
    from aiortc import RTCPeerConnection

logger = logging.getLogger(__name__)

# Bitrate ceilings (project plan, stage 9В): aiortc's own MAX_BITRATE never
# lets a stream past 1.5 Mbps no matter how good the network is - the main
# cause of the soft/mushy picture over a real internet link. Different
# ceilings for P2P vs relay because relay traffic (through the project's
# TURN server) spends the VPS's own 25 Mbit/s uplink; P2P traffic bypasses
# the server entirely.
BITRATE_CEILING_P2P = 10_000_000
BITRATE_CEILING_RELAY = 4_000_000

# VP8 encoder settings (project plan, stage 9В): aiortc tunes for minimum
# encode latency at any cost; this project prioritizes picture quality over
# encode speed instead. Starting values - to be refined after a real
# measurement pass.
CPU_USED = -2
NOISE_SENSITIVITY = 0
STATIC_THRESH = 100
QMAX = 40

_SELF_TEST_WIDTH = 320
_SELF_TEST_HEIGHT = 240

_original_encode = vpx.Vp8Encoder.encode
_patched = False

# Encoder instances that already got the qmax-drift warning below - a
# WeakSet (not an attribute on the encoder itself) so this doesn't inject
# state into a foreign class, and doesn't keep encoders alive past their
# natural lifetime.
_qmax_drift_warned: "weakref.WeakSet[vpx.Vp8Encoder]" = weakref.WeakSet()


def _should_recreate_codec(encoder: "vpx.Vp8Encoder", frame: Any) -> bool:
    """Byte-for-byte copy of the invalidation condition inside aiortc
    1.14.0's ``Vp8Encoder.encode()`` (``aiortc/codecs/vpx.py``, lines
    197-204):

    .. code-block:: python

        if self.codec and (
            frame.width != self.codec.width
            or frame.height != self.codec.height
            # We only adjust bitrate if it changes by over 10%.
            or abs(self.target_bitrate - self.codec.bit_rate) / self.codec.bit_rate
            > 0.1
        ):
            self.codec = None

    Kept as an exact copy rather than a "logically equivalent" rewrite on
    purpose - a hand-simplified version (e.g. guarding
    ``codec.bit_rate`` truthiness before dividing) would silently stop
    matching upstream's own behaviour the moment that guard's assumption
    turned out to be wrong, and there'd be nothing to diff the rewrite
    against. If aiortc's own condition ever changes, this function is
    meant to be updated by copying the new one in verbatim again, not by
    reasoning about whether the existing rewrite "still covers it".
    """
    codec = encoder.codec
    if not codec:
        return False
    bit_rate = cast(int, codec.bit_rate)
    return bool(
        frame.width != codec.width
        or frame.height != codec.height
        or abs(encoder.target_bitrate - bit_rate) / bit_rate > 0.1
    )


def _configure_tuned_codec(encoder: "vpx.Vp8Encoder", frame: Any) -> None:
    """Re-implements the codec-(re)creation half of aiortc's
    ``Vp8Encoder.encode()`` (aiortc 1.14.0, ``aiortc/codecs/vpx.py``,
    the ``if self.codec is None:`` block) with this project's settings
    instead of aiortc's latency-oriented defaults.

    Deliberately only the *creation* half is copied here - actual frame
    encoding still happens inside the untouched original ``encode()``
    (see :func:`_tuned_encode`), which sees ``encoder.codec`` already set
    to a context of the right size/bitrate and skips its own creation
    branch entirely. This avoids two sharper edges a full-method
    monkeypatch would have: it can't be built by pulling the method's
    source text apart at runtime (``inspect.getsource`` raises ``OSError``
    against a PyInstaller-frozen build, which ships compiled bytecode with
    no ``.py`` sources next to it - this has to work identically in
    ``uv run`` and in the installed ``.exe``), and it never touches
    ``encode()``'s name-mangled ``self.__target_bitrate`` at all (this
    function isn't a method of ``Vp8Encoder``, so no mangling applies) -
    it uses the public ``target_bitrate`` property instead, which reads
    the same value.

    Uses :func:`_should_recreate_codec` for aiortc's own invalidation
    condition (context recreated on a frame size change or a >10% bitrate
    change) - without it, the stage 9Б downscale ladder would keep
    encoding at the wrong resolution after a switch.
    """
    if _should_recreate_codec(encoder, frame):
        encoder.codec = None
    if encoder.codec is not None:
        return

    codec = av.CodecContext.create("libvpx", "w")
    codec.width = frame.width
    codec.height = frame.height
    codec.bit_rate = encoder.target_bitrate
    codec.pix_fmt = "yuv420p"
    codec.gop_size = 3000  # kf_max_dist
    codec.qmin = 2  # rc_min_quantizer
    codec.qmax = QMAX  # rc_max_quantizer
    codec.options = {
        "bufsize": str(encoder.target_bitrate),
        "cpu-used": str(CPU_USED),
        "deadline": "realtime",
        "lag-in-frames": "0",
        "minrate": str(encoder.target_bitrate),
        "maxrate": str(encoder.target_bitrate),
        "noise-sensitivity": str(NOISE_SENSITIVITY),
        "overshoot-pct": "15",
        "partitions": "0",
        "static-thresh": str(STATIC_THRESH),
        "undershoot-pct": "100",
    }
    codec.thread_count = number_of_threads(frame.width * frame.height, multiprocessing.cpu_count())
    encoder.codec = codec


def _tuned_encode(
    self: "vpx.Vp8Encoder", frame: Any, force_keyframe: bool = False
) -> tuple[list[bytes], int]:
    _configure_tuned_codec(self, frame)
    result: tuple[list[bytes], int] = _original_encode(self, frame, force_keyframe=force_keyframe)
    # Project plan, stage 9В followup: catches the tuning being silently
    # lost mid-session - e.g. if a future aiortc version's original
    # encode() ever replaces self.codec itself instead of only reading it,
    # _configure_tuned_codec's settings would be quietly overwritten and
    # nothing else here would notice. Logged once per encoder instance
    # (there's exactly one per session, but this still avoids a warning on
    # every single frame if it ever does happen).
    codec = self.codec
    if codec is not None and codec.qmax != QMAX and self not in _qmax_drift_warned:
        _qmax_drift_warned.add(self)
        logger.warning(
            "codec_tuning: codec.qmax drifted to %s (expected %s) after encode() - "
            "the VP8 quality tuning may have been silently overwritten mid-session",
            codec.qmax,
            QMAX,
        )
    return result


def _self_test() -> bool:
    """Runs one real encode through the not-yet-committed patch to decide
    whether it's safe to apply. Deliberately behavioural, not
    source-text-based (see the module docstring) - this has to give the
    same answer in dev and in the frozen build.

    Raises on any failure rather than swallowing it - :func:`apply_codec_tuning`
    is the one place that decides how to log a failure, and it can only
    tell a genuine exception apart from a clean "ran fine but the result
    was wrong" if this doesn't collapse both into the same ``False``
    (see its own docstring for why that distinction matters for logging).
    A clean, no-exception failure still returns ``False`` rather than
    raising - there's nothing exceptional about the self-test correctly
    detecting a mismatch.
    """
    started = time.monotonic()
    try:
        if not (
            isinstance(getattr(vpx, "MAX_BITRATE", None), int)
            and isinstance(getattr(vpx, "MIN_BITRATE", None), int)
        ):
            return False
        encoder = vpx.Vp8Encoder()
        frame = av.VideoFrame(width=_SELF_TEST_WIDTH, height=_SELF_TEST_HEIGHT, format="yuv420p")
        frame.pts = 0
        frame.time_base = VIDEO_TIME_BASE
        _configure_tuned_codec(encoder, frame)
        payloads, _timestamp = _original_encode(encoder, frame)
        return bool(payloads) and encoder.codec is not None and encoder.codec.qmax == QMAX
    finally:
        logger.info("codec_tuning: self-test took %.1fms", (time.monotonic() - started) * 1000)


def apply_codec_tuning() -> None:
    """Idempotent; call explicitly once per process at session start (not
    a side effect of import). Only commits the patch if :func:`_self_test`
    passes against the actually-installed aiortc/av/libvpx - if it
    doesn't (a version drifted despite the ``==`` pin), the session runs
    with aiortc's stock VP8 settings instead of crashing or silently
    running a mismatched patch.
    """
    global _patched
    if _patched:
        return
    try:
        passed = _self_test()
    except Exception:
        # logger.exception(), not error(): this is inside a live except
        # block, so the traceback is real and useful here - calling
        # exception() from outside one (e.g. after catching-and-swallowing
        # inside _self_test itself, as an earlier version of this function
        # did) just logs a misleading "NoneType: None" instead of the
        # actual cause, which is why _self_test doesn't catch its own
        # exceptions any more.
        logger.exception(
            "codec_tuning: self-test raised - leaving VP8 encoder settings at aiortc's defaults"
        )
        return
    if not passed:
        # A clean False (no exception) - e.g. the resulting qmax didn't
        # match. Nothing to show a traceback for, so error() here is
        # correct, not a shortcut.
        logger.error(
            "codec_tuning: self-test failed against the installed aiortc/av - "
            "leaving VP8 encoder settings at aiortc's defaults"
        )
        return
    vpx.Vp8Encoder.encode = _tuned_encode  # type: ignore[method-assign]
    _patched = True
    logger.info("codec_tuning: VP8 quality tuning applied")


def set_bitrate_ceiling(is_relay: bool) -> None:
    """Sets aiortc's process-wide VP8 bitrate ceiling for the path type of
    the session that just connected.

    TODO(production): ``vpx.MAX_BITRATE`` is a module-level global in
    aiortc, shared by the whole process - correct only as long as the host
    serves at most one active session at a time, which is the case today
    (the UI and ``HostSession.stop_session()`` both talk about "the"
    current session, singular). A future multi-session host would need a
    per-connection ceiling instead, which aiortc doesn't support without
    forking further than this module already does.
    """
    vpx.MAX_BITRATE = BITRATE_CEILING_RELAY if is_relay else BITRATE_CEILING_P2P


def log_and_get_pair_type(pc: "RTCPeerConnection") -> bool:
    """Logs the ICE candidate pair type the session ended up using and
    returns whether it's relay (vs P2P). ``getStats()`` on the pinned
    aiortc version doesn't expose ICE pair stats, so this is the only way
    today - reading ``aioice.ice.Connection._nominated`` through
    ``pc.sctp.transport.transport._connection`` two layers of private
    aiortc/aioice internals deep. If any link in that chain is missing
    (aioice/aiortc internals renamed) this doesn't take the session down -
    it logs a warning and conservatively assumes relay (the lower
    ceiling).
    """
    try:
        connection = pc.sctp.transport.transport._connection  # type: ignore[union-attr]
        nominated: dict[Any, Any] = connection._nominated
        pair_types = set()
        for pair in nominated.values():
            local_type = pair.local_candidate.type
            remote_type = pair.remote_candidate.type
            pair_types.add((local_type, remote_type))
            logger.info("ICE candidate pair in use: local=%s remote=%s", local_type, remote_type)
        is_relay = any(local == "relay" or remote == "relay" for local, remote in pair_types)
        if any(local == "relay" and remote == "relay" for local, remote in pair_types):
            logger.info(
                "Both sides of the ICE pair are relay candidates - wasteful, not acted on yet"
            )
        return is_relay
    except Exception:
        logger.warning(
            "codec_tuning: couldn't determine ICE pair type (aioice/aiortc internals changed?) - "
            "assuming relay",
            exc_info=True,
        )
        return True
