"""Persistent device identity (project plan, stage 8А).

A stable device ID plus an Ed25519 keypair, generated once and stored under
``%LOCALAPPDATA%\\KDDesk\\``, that survive app restarts and updates. This is
the foundation stage 8Б's trust-on-first-use mechanism builds on (not
implemented here - see PROJECT_PLAN.md, stage 8Б): the ID is the device's
"name", the key is proof of owning that name. ``fingerprint()`` (a hash of
the *public* key) is the only thing this stage's duplicate-registration
check needs - the private key itself isn't used for anything yet, it's
loaded/generated now so stage 8Б's challenge-response signing has it ready
without another on-disk format migration.

``cryptography`` is already an installed dependency (pulled in transitively
by ``aiortc`` - see ``client/uv.lock``), so this adds nothing new.
"""

import hashlib
import logging
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
    load_pem_private_key,
)
from pydantic import BaseModel, ValidationError

from app.paths import kddesk_data_dir

logger = logging.getLogger(__name__)

_FORMAT_VERSION = 1
_DEVICE_ID_RE = re.compile(r"^[1-9]\d{8}$")


def is_valid_device_id(value: str) -> bool:
    """9 decimal digits, no leading zero (project plan, stage 8А) - a
    postal-code-like format, easy to read aloud/dictate, with ~9*10^8
    possible values (plenty for a not-brute-forceable-by-guessing ID space,
    unlike the old 6-hex-char one-shot IDs this replaces)."""
    return bool(_DEVICE_ID_RE.match(value))


def _generate_device_id() -> str:
    return str(secrets.randbelow(900_000_000) + 100_000_000)


class _IdentityFile(BaseModel):
    """On-disk shape of ``identity.json``. Unknown fields are ignored (the
    pydantic default) rather than rejected - project plan, stage 8Б's rule
    that every data file carries ``format_version`` and tolerates fields
    added by a newer version it doesn't understand yet."""

    format_version: int
    device_id: str


@dataclass(frozen=True)
class DeviceIdentity:
    """A device's persistent identity: a stable ID plus the Ed25519 keypair
    backing it."""

    device_id: str
    private_key: Ed25519PrivateKey

    def fingerprint(self) -> str:
        """SHA-256 of the raw public key bytes, hex-encoded."""
        public_bytes = self.private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        return hashlib.sha256(public_bytes).hexdigest()

    def public_key_hex(self) -> str:
        """Raw public key bytes, hex-encoded - sent over the wire (project
        plan, stage 8Б) so the receiving side can verify a signature *and*
        recompute :meth:`fingerprint` to check it against a remembered one.
        A fingerprint alone (one-way hash) can't be used to verify a
        signature - the actual key is needed for that."""
        public_bytes = self.private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        return public_bytes.hex()

    def sign(self, data: bytes) -> str:
        """Hex-encoded Ed25519 signature over ``data``."""
        return self.private_key.sign(data).hex()


def verify_signature(public_key_hex: str, data: bytes, signature_hex: str) -> bool:
    """Check a hex-encoded signature against a hex-encoded raw Ed25519
    public key (project plan, stage 8Б). Verifying doesn't need a
    :class:`DeviceIdentity` (no private key involved), hence a free
    function rather than a method - the caller only ever has the *other*
    side's public key, never a full identity for it."""
    try:
        public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))
        public_key.verify(bytes.fromhex(signature_hex), data)
    except (InvalidSignature, ValueError):
        return False
    return True


def _quarantine(path: Path) -> None:
    """Renames ``path`` to ``path.bak`` (overwriting any previous backup) -
    never deletes a file that failed to load, in case it's ever needed for
    recovery/debugging."""
    if not path.exists():
        return
    backup = path.with_name(path.name + ".bak")
    path.replace(backup)


def _try_load(identity_path: Path, key_path: Path) -> DeviceIdentity | None:
    if not identity_path.exists() or not key_path.exists():
        return None
    try:
        data = _IdentityFile.model_validate_json(identity_path.read_text(encoding="utf-8"))
        if data.format_version != _FORMAT_VERSION:
            raise ValueError(f"unsupported format_version {data.format_version}")
        if not is_valid_device_id(data.device_id):
            raise ValueError(f"invalid device_id {data.device_id!r}")
        private_key = load_pem_private_key(key_path.read_bytes(), password=None)
        if not isinstance(private_key, Ed25519PrivateKey):
            raise ValueError("identity_key.pem is not an Ed25519 key")
    except (OSError, ValueError, ValidationError) as exc:
        logger.warning("Stored identity is unreadable/invalid (%s) - creating a new one.", exc)
        _quarantine(identity_path)
        _quarantine(key_path)
        return None
    return DeviceIdentity(device_id=data.device_id, private_key=private_key)


def _create(identity_path: Path, key_path: Path) -> DeviceIdentity:
    device_id = _generate_device_id()
    private_key = Ed25519PrivateKey.generate()
    # TODO(production): identity_key.pem is stored unencrypted - encrypt it
    # with DPAPI (win32crypt.CryptProtectData) before this ships to real
    # users. Not sensitive yet on its own (nothing depends on this key being
    # secret until stage 8Б's trust model does), but there's no reason to
    # leave a private key in plaintext longer than necessary either.
    key_path.write_bytes(
        private_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    )
    identity_path.write_text(
        _IdentityFile(format_version=_FORMAT_VERSION, device_id=device_id).model_dump_json(),
        encoding="utf-8",
    )
    logger.info("Created a new device identity: %s", device_id)
    return DeviceIdentity(device_id=device_id, private_key=private_key)


def load_or_create_identity(directory: Path | None = None) -> DeviceIdentity:
    """Load the persistent identity from ``directory`` (default:
    ``kddesk_data_dir()``), creating one on first run. ``directory`` exists
    as a parameter purely so tests can point this at a ``tmp_path`` instead
    of the real per-user data directory."""
    directory = directory if directory is not None else kddesk_data_dir()
    directory.mkdir(parents=True, exist_ok=True)
    identity_path = directory / "identity.json"
    key_path = directory / "identity_key.pem"

    identity = _try_load(identity_path, key_path)
    if identity is not None:
        return identity
    return _create(identity_path, key_path)
