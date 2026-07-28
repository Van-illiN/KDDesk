"""In-memory per-device password-attempt lockout (project plan, stage 8Е).

Before this stage, one password guess cost exactly one signaling OFFER,
already rate-limited server-side (5/min - see
signaling-server/app/rate_limiter.py). Stage 8Е lets one admitted
connection make up to 3 password attempts (see host_session.py's
_run_auth) before the host asks for a fresh one - without a lockout here,
that would triple the effective guessing rate (5 offers/min x 3 attempts =
15 guesses/min instead of 5).
"""

import time

_LOCKOUT_SECONDS = 300.0


class PasswordLockout:
    """Lives for the whole ``HostSession`` lifetime (constructed once,
    never reset between individual peer connections) - the whole point is
    to remember a device_id across reconnect attempts, not just within one.

    Defense-in-depth, NOT the primary barrier: a lockout keyed by device_id
    is trivially bypassed by picking a different, not-yet-locked-out
    device_id - the attacker chooses it freely, nothing here verifies
    ownership of an ID before this check runs. The primary barrier remains
    the confirmation popup (:meth:`HostSession._try_admit_stranger`) - every
    stranger's connection attempt already requires a human to explicitly
    allow it. This is written directly so nobody later concludes that,
    since a lockout exists, the popup could be made optional.

    Doesn't count failures itself - deciding "that's enough attempts" and
    what the limit is (``_MAX_PASSWORD_ATTEMPTS``) stays entirely in
    ``host_session.py``'s ``_run_auth``; this class only remembers "who is
    locked out until when", not a second copy of the attempt count.
    """

    def __init__(self, lockout_seconds: float = _LOCKOUT_SECONDS) -> None:
        self._lockout_seconds = lockout_seconds
        self._locked_until: dict[str, float] = {}

    def is_locked_out(self, device_id: str, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        until = self._locked_until.get(device_id)
        return until is not None and current < until

    def record_lockout(self, device_id: str, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        self._locked_until[device_id] = current + self._lockout_seconds
