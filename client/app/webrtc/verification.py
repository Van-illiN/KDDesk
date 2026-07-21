"""Pure E2EE fingerprint-verification logic for the "auth" DataChannel.

Deliberately has no asyncio/aiortc/pydantic imports - only hmac/hashlib
from the standard library - so it's trivial to unit-test in isolation (see
client/tests/test_verification.py).

Defends against the signaling server (or anyone able to tamper with what it
relays) substituting a different DTLS certificate mid-handshake: both sides
sign the certificate fingerprints they actually observed with a password
neither side ever sends over the wire, so an attacker who doesn't know the
password can't forge a message the other side will accept, no matter what
SDP it managed to relay.
"""

import hashlib
import hmac
from typing import Literal

Role = Literal["host", "controller"]


def extract_fingerprint(sdp: str) -> str | None:
    """Return the ``a=fingerprint:`` value from an SDP blob, or ``None`` if absent.

    One DTLS certificate (and thus one fingerprint) is used for every
    media/data section within a single SDP, so the first occurrence found
    is enough - no need to collect every line.
    """
    for line in sdp.splitlines():
        line = line.strip()
        if line.startswith("a=fingerprint:"):
            return line[len("a=fingerprint:") :].strip()
    return None


def _signed_bytes(role: Role, fp_host: str, fp_controller: str) -> bytes:
    # Including the role in the signed data is what stops a reflection
    # attack: without it, an attacker who can't compute the HMAC (doesn't
    # know the password) could still defeat verification just by echoing
    # one side's own outgoing message back to it as if it were the peer's.
    return f"{role}|{fp_host}|{fp_controller}".encode()


def build_auth_message(role: Role, password: str, fp_host: str, fp_controller: str) -> str:
    """Compute the hex-encoded HMAC-SHA256 that ``role`` sends over the auth channel."""
    digest = hmac.new(
        password.encode(), _signed_bytes(role, fp_host, fp_controller), hashlib.sha256
    )
    return digest.hexdigest()


def verify_auth_message(
    expected_role: Role,
    received_hex: str,
    password: str,
    fp_host: str,
    fp_controller: str,
) -> bool:
    """Check a hex HMAC received from ``expected_role`` against what it should be.

    Uses ``hmac.compare_digest`` (constant-time) rather than ``==`` so the
    comparison itself can't leak timing information about how many bytes
    matched.
    """
    expected = build_auth_message(expected_role, password, fp_host, fp_controller)
    return hmac.compare_digest(expected, received_hex)
