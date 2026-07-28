"""Shared update-manifest definitions (project plan, stage 8Д).

Single source of truth for ``version.json`` - the small signed document
served from ``https://kddesk.su/download/version.json`` that tells an
installed KDDesk which version is current, where to download it and
whether the update is optional.

Two sides depend on this module and they run on different machines:

* the *signing* side (``client/release_tools.py``, stage 8Д.2) builds the
  manifest and signs it with the release private key, which lives only on
  the developer's machine and never reaches the VPS;
* the *verifying* side (``client/app/updater.py``, stage 8Д.1) checks that
  signature against the public keys baked into the build
  (``client/app/update_keys.py``).

Why a signature at all, when the manifest already carries a SHA256: the
checksum sits on the same server as the ``.exe``, so whoever breaks into
the VPS controls both. The private key does not live there, so a forged
manifest cannot be signed. The checksum protects against a corrupted
download; the signature protects against a compromised server.

Deliberately *not* part of ``protocol.py``: that file is the WebSocket
signaling protocol, spoken between client and signaling-server. The
update manifest is a static file served over HTTPS and is never sent
through signaling - and ``deploy-signaling.ps1`` only ever ships
``shared/protocol.py`` to the VPS, so this module stays off the server.
"""

import base64
import binascii
import json
import re
from collections.abc import Sequence

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from pydantic import BaseModel, ConfigDict

MANIFEST_FORMAT_VERSION = 1
"""Bumped only when the *meaning* of existing fields changes. Adding an
optional field does not need a bump - see ``UpdateManifest`` on why the
client must read this before parsing the rest."""

DOWNLOAD_BASE_URL = "https://kddesk.su/download/"
"""Public base URL of the download directory - the single place this
address is written down. ``client/release_tools.py`` builds every manifest
``url`` from it and hands it (plus the matching server-side directory) to
``release.ps1`` via ``release_tools.py show-config``, so the address can
never drift between the manifest and the upload target."""

_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


class UpdateManifest(BaseModel):
    """Contents of ``version.json``.

    ``extra="forbid"`` is load-bearing, not tidiness. Pydantic's default is
    to *drop* unknown fields on parse, and ``canonical_bytes`` below signs
    whatever survived parsing - so a manifest carrying a field this build
    doesn't know about would be canonicalized without it, the signature
    would not match, and the only symptom anywhere would be "updates just
    stop arriving", with nothing in the logs pointing at the cause.
    Failing loudly at parse time is the recoverable version of that bug.

    TODO(8Д.1): the verifying client must therefore read ``format_version``
    out of the raw JSON *before* validating against this model. Otherwise a
    manifest from a future format fails validation, the client treats it as
    unreadable, and the "please update manually" banner - the one case
    where a future manifest actually has something to say - never shows.
    """

    model_config = ConfigDict(extra="forbid")

    format_version: int = MANIFEST_FORMAT_VERSION
    version: str
    url: str
    sha256: str
    size: int
    min_supported_version: str
    release_notes: str
    signature: str | None = None


def canonical_bytes(manifest: UpdateManifest) -> bytes:
    """Bytes that get signed: the manifest minus ``signature``.

    This must be the only implementation of this in the monorepo. If the
    signing side and the verifying side ever canonicalize even slightly
    differently - a space after a separator, a different key order - no
    signature ever matches again, and the symptom on every installed copy
    is silence: updates simply stop arriving. Hence one function, imported
    by both sides, rather than "the same" code written twice.
    """
    payload = manifest.model_dump(exclude={"signature"})
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def sign_manifest(manifest: UpdateManifest, private_key: Ed25519PrivateKey) -> UpdateManifest:
    """Returns a copy of ``manifest`` with ``signature`` filled in."""
    raw = private_key.sign(canonical_bytes(manifest))
    return manifest.model_copy(update={"signature": base64.b64encode(raw).decode("ascii")})


def verify_manifest(manifest: UpdateManifest, public_keys: Sequence[Ed25519PublicKey]) -> bool:
    """True if ``manifest.signature`` was produced by any of ``public_keys``.

    Takes a *sequence* on purpose: rotating the release key otherwise means
    visiting every installed machine by hand. With a list, a rotation is
    two ordinary releases - first one trusting both the old and the new
    key, then, once everyone has picked it up, one trusting only the new.
    A key that is not first in the list must verify exactly as well as the
    first one.

    Note the encoding: ``client/app/identity.py`` uses hex for its own
    signatures, this uses base64. That is deliberate - the manifest is an
    external, published format where base64 is the convention - so don't
    "fix" the inconsistency.
    """
    if manifest.signature is None:
        return False
    try:
        raw = base64.b64decode(manifest.signature, validate=True)
    except (binascii.Error, ValueError):
        return False

    signed = canonical_bytes(manifest)
    for public_key in public_keys:
        try:
            public_key.verify(raw, signed)
        except InvalidSignature:
            continue
        return True
    return False


def parse_version(value: str) -> tuple[int, int, int]:
    """Strict ``X.Y.Z`` -> ``(x, y, z)``. Anything else raises ValueError.

    Strict because every version string in this project is produced by
    ``bump-version.ps1``, which only ever writes ``X.Y.Z``. Accepting
    ``v1.2.3`` or ``1.2`` here would only let a typo travel further before
    being noticed.
    """
    if not _VERSION_RE.match(value):
        raise ValueError(f"not a valid X.Y.Z version: {value!r}")
    major, minor, patch = value.split(".")
    return int(major), int(minor), int(patch)


def compare_versions(a: str, b: str) -> int:
    """-1 / 0 / 1, comparing ``a`` against ``b`` numerically."""
    parsed_a = parse_version(a)
    parsed_b = parse_version(b)
    if parsed_a < parsed_b:
        return -1
    if parsed_a > parsed_b:
        return 1
    return 0


def derive_min_supported(new_version: str, current_manifest: UpdateManifest | None) -> str:
    """Value for ``min_supported_version`` of the release being published.

    Derived rather than typed in by hand: this field is what makes the
    client show an update banner with no "Later" button, so getting it
    wrong blocks a working application for real people. The rule follows
    the digit semantics (see README, "Выпуск релиза"):

    * no manifest on the server yet (first release) -> the new version;
    * major or minor changed (a compatibility-relevant release) -> the new
      version, i.e. everyone must take it;
    * only the patch changed (bug fixes) -> carry the current server value
      over unchanged, so a fix doesn't retroactively force an upgrade.
    """
    if current_manifest is None:
        return new_version

    new_major, new_minor, _ = parse_version(new_version)
    old_major, old_minor, _ = parse_version(current_manifest.version)
    if (new_major, new_minor) != (old_major, old_minor):
        return new_version
    return current_manifest.min_supported_version
