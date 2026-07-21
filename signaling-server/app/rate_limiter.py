"""In-memory sliding-window rate limiter for OFFER attempts.

Pure logic (no FastAPI/WebSocket imports) so it's easy to unit-test - see
signaling-server/tests/test_rate_limiter.py. Limits how many connection
attempts one sender can make against one target per minute, independent of
password strength - without this, a bad actor could brute-force a target's
password by sending unlimited OFFERs (E2EE verification in
client/app/webrtc/verification.py only fires after the WebRTC connection is
already established, which is too late to be a rate limit by itself).

TODO(prod): counters are per-process and reset on restart - move them to
Redis once the server runs as more than one instance (see project plan,
stage 8), otherwise a client could dodge the limit by hitting a different
instance.
"""

import time
from collections import defaultdict, deque

_WINDOW_SECONDS = 60.0
_MAX_ATTEMPTS_PER_WINDOW = 5


class OfferRateLimiter:
    """Tracks OFFER attempts per ``(sender_id, target_id)`` pair."""

    def __init__(
        self,
        max_attempts: int = _MAX_ATTEMPTS_PER_WINDOW,
        window_seconds: float = _WINDOW_SECONDS,
    ) -> None:
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._attempts: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def allow(self, sender_id: str, target_id: str, now: float | None = None) -> bool:
        """Record an attempt and return whether it's within the allowed rate."""
        current = time.monotonic() if now is None else now
        attempts = self._attempts[(sender_id, target_id)]
        cutoff = current - self._window_seconds
        while attempts and attempts[0] < cutoff:
            attempts.popleft()
        if len(attempts) >= self._max_attempts:
            return False
        attempts.append(current)
        return True
