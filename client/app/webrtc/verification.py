"""Pure E2EE fingerprint-verification logic for the "auth" DataChannel.

Deliberately has no asyncio/aiortc/pydantic imports - only stdlib hmac/
hashlib plus ``cryptography`` (project plan, stage 8Ж - already a
transitive dependency via aiortc, see client/app/identity.py; no new
dependency) - so it stays trivial to unit-test in isolation (see
client/tests/test_verification.py) and safe to call from a worker thread.

**Callers must run :func:`derive_session_key` via ``asyncio.to_thread``.**
Scrypt at this module's cost parameters takes tens to low hundreds of
milliseconds of pure CPU - calling it directly from a coroutine stalls the
whole event loop for that long, including WebRTC/signaling processing
(the same class of problem already documented elsewhere in this project
for other blocking calls). This module stays synchronous on purpose so it
can't accidentally hide that cost behind an ``await`` that looks cheap -
the ``asyncio.to_thread`` wrapping is the caller's responsibility
(``host_session.py``/``controller_session.py``), not this module's.

Defends against the signaling server (or anyone able to tamper with what it
relays) substituting a different DTLS certificate mid-handshake: both sides
sign the certificate fingerprints they actually observed with a key neither
side ever sends over the wire, so an attacker who doesn't know the password
can't forge a message the other side will accept, no matter what SDP it
managed to relay.

**Why scrypt (project plan, stage 8Ж).** The two DTLS fingerprints signed
below are not secret - both sides observe both of them directly from SDP,
and after stage 8Е.2 the controller sends its HMAC first, before the host
proves anything back. That means anyone who captures a single HMAC (a
wrong target device_id is enough) has everything needed to brute-force the
password entirely offline, at whatever rate a GPU/ASIC can compute
HMAC-SHA256 - billions of guesses/sec, seconds to crack a human-chosen
password. Deriving the HMAC key through scrypt instead of using the
password directly makes each guess expensive instead, at the cost of a
one-time delay per real handshake attempt.
"""

import hashlib
import hmac
from typing import Literal

from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

Role = Literal["host", "controller"]

# "Interactive login" cost parameters per cryptography's own Scrypt docs
# (https://cryptography.io/en/latest/hazmat/primitives/key-derivation-functions/#cryptography.hazmat.primitives.kdf.scrypt.Scrypt)
# - a human is waiting synchronously for this, unlike an at-rest secret
# (which would use a much higher n). Measured on the dev machine: ~55-73ms
# per derivation, comfortably under the ~300ms budget this stage set as
# the ceiling before parameters would need reconsidering.
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_KEY_LENGTH = 32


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


def derive_session_key(password: str, fp_host: str, fp_controller: str) -> bytes:
    """Scrypt-derives the HMAC key from the session password (project plan,
    stage 8Ж), salted with both DTLS fingerprints in the same fixed,
    host-first canonical order :func:`_signed_bytes` already uses for the
    signed message itself - both sides already observe both fingerprints
    independently, so no extra exchange is needed for them to derive the
    byte-identical key.

    **Order is load-bearing.** If the two sides ever disagreed on which
    fingerprint comes first, they'd derive different keys and every
    handshake would fail silently - a wrong-password-shaped failure with
    no other symptom pointing at the real cause. Never change this order
    on one side without changing it identically on the other.

    Deliberately synchronous and CPU-bound (see module docstring) -
    callers on the event loop MUST wrap this in ``asyncio.to_thread``.
    """
    salt = f"{fp_host}|{fp_controller}".encode()
    kdf = Scrypt(salt=salt, length=_SCRYPT_KEY_LENGTH, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    return kdf.derive(password.encode())


def _signed_bytes(role: Role, fp_host: str, fp_controller: str) -> bytes:
    # Including the role in the signed data is what stops a reflection
    # attack: without it, an attacker who can't compute the HMAC (doesn't
    # know the key) could still defeat verification just by echoing one
    # side's own outgoing message back to it as if it were the peer's.
    return f"{role}|{fp_host}|{fp_controller}".encode()


def build_auth_message(role: Role, key: bytes, fp_host: str, fp_controller: str) -> str:
    """Compute the hex-encoded HMAC-SHA256 that ``role`` sends over the auth
    channel, keyed by a scrypt-derived key (see :func:`derive_session_key`)
    rather than the raw password (project plan, stage 8Ж)."""
    digest = hmac.new(key, _signed_bytes(role, fp_host, fp_controller), hashlib.sha256)
    return digest.hexdigest()


def verify_auth_message(
    expected_role: Role,
    received_hex: str,
    key: bytes,
    fp_host: str,
    fp_controller: str,
) -> bool:
    """Check a hex HMAC received from ``expected_role`` against what it should be.

    Uses ``hmac.compare_digest`` (constant-time) rather than ``==`` so the
    comparison itself can't leak timing information about how many bytes
    matched.
    """
    expected = build_auth_message(expected_role, key, fp_host, fp_controller)
    return hmac.compare_digest(expected, received_hex)


def trust_signed_bytes(challenge: str, fp_host: str, fp_controller: str) -> bytes:
    """Bytes a trusted controller signs with its Ed25519 key over the
    "trust" DataChannel (project plan, stage 8Б) - the same MITM defense as
    :func:`build_auth_message`'s password HMAC, just asymmetric instead of
    shared-secret: binding the signature to the fingerprints *actually
    observed* on the signing side means a signature the host successfully
    verifies against its *own* observed fingerprints proves there's no
    tampered DTLS certificate in between, exactly like the password path.
    No role tag needed here (unlike ``_signed_bytes``) - only the controller
    ever signs in this protocol, so there's no reflection attack to guard
    against by including one.
    """
    return f"{challenge}|{fp_host}|{fp_controller}".encode()
