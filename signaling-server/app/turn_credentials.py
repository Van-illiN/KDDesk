"""Ephemeral TURN credentials via coturn's use-auth-secret scheme (project
plan, stage 7.0).

Pure logic (no FastAPI/asyncio imports) so it's easy to unit-test - see
signaling-server/tests/test_turn_credentials.py. Generates short-lived
username/credential pairs a client can use to authenticate against a
coturn TURN server configured with ``use-auth-secret`` (coturn's REST API
credential mechanism): the server and coturn share a static secret, and
anyone holding it can mint a time-limited credential without coturn having
to store per-user accounts.

HMAC-SHA1 is coturn's use-auth-secret protocol requirement, not our choice
of algorithm - for credentials that expire within the hour, this is an
accepted use of SHA1 (it's not being used anywhere as a general-purpose
integrity/security primitive, only to satisfy coturn's fixed wire format).
"""

import base64
import hashlib
import hmac
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class TurnCredentials:
    """Everything a client needs to add a TURN entry to its ICE configuration."""

    urls: list[str]
    username: str
    credential: str
    ttl_seconds: int


def generate_turn_credentials(
    device_id: str,
    secret: str,
    ttl_seconds: int,
    urls: list[str],
    now: float | None = None,
) -> TurnCredentials:
    """Mint a coturn use-auth-secret credential valid for ``ttl_seconds``.

    ``now`` lets tests fix the clock instead of mocking ``time.time``
    (same pattern as ``OfferRateLimiter.allow``, see app/rate_limiter.py).
    Raises ``ValueError`` if ``secret`` is empty - there's no meaningful
    credential to generate without one, and silently returning garbage
    would be worse than failing loudly at the call site.
    """
    if not secret:
        raise ValueError("Cannot generate TURN credentials without a secret")

    current = time.time() if now is None else now
    username = f"{int(current + ttl_seconds)}:{device_id}"
    digest = hmac.new(secret.encode(), username.encode(), hashlib.sha1).digest()
    credential = base64.b64encode(digest).decode()
    return TurnCredentials(
        urls=urls, username=username, credential=credential, ttl_seconds=ttl_seconds
    )
