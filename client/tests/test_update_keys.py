"""Guards against the empty-tuple failure mode (project plan, stage 8Д.1):
an empty ``TRUSTED_RELEASE_PUBLIC_KEYS`` makes every manifest fail
verification silently (project plan's accepted behaviour for a missing
key), which looks exactly like "updates just stopped arriving" with nothing
in the logs pointing at the cause. These tests, plus the equivalent checks
in ``build.ps1``/``release.ps1``, are the guard rails against that ever
being the *unintentional* state.
"""

import base64

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app.update_keys import TRUSTED_RELEASE_PUBLIC_KEYS


def test_key_tuple_is_not_empty() -> None:
    assert len(TRUSTED_RELEASE_PUBLIC_KEYS) > 0


def test_every_key_is_a_valid_32_byte_ed25519_public_key() -> None:
    for key in TRUSTED_RELEASE_PUBLIC_KEYS:
        raw = base64.b64decode(key, validate=True)
        assert len(raw) == 32
        Ed25519PublicKey.from_public_bytes(raw)  # raises on anything invalid


def test_keys_are_not_accidentally_duplicated() -> None:
    assert len(TRUSTED_RELEASE_PUBLIC_KEYS) == len(set(TRUSTED_RELEASE_PUBLIC_KEYS))
