"""Tests for client/app/identity.py (project plan, stage 8А).

All tests use ``tmp_path`` via ``load_or_create_identity(directory=...)`` -
never the real ``%LOCALAPPDATA%``.
"""

import json
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from app.identity import is_valid_device_id, load_or_create_identity


def test_device_id_format_is_9_digits_no_leading_zero(tmp_path: Path) -> None:
    identity = load_or_create_identity(tmp_path)
    assert len(identity.device_id) == 9
    assert identity.device_id.isdigit()
    assert identity.device_id[0] != "0"
    assert is_valid_device_id(identity.device_id)


def test_first_run_creates_identity_files(tmp_path: Path) -> None:
    load_or_create_identity(tmp_path)
    assert (tmp_path / "identity.json").exists()
    assert (tmp_path / "identity_key.pem").exists()


def test_identity_json_has_format_version(tmp_path: Path) -> None:
    load_or_create_identity(tmp_path)
    data = json.loads((tmp_path / "identity.json").read_text(encoding="utf-8"))
    assert data["format_version"] == 1


def test_reloading_returns_the_same_id_and_key(tmp_path: Path) -> None:
    first = load_or_create_identity(tmp_path)
    second = load_or_create_identity(tmp_path)
    assert second.device_id == first.device_id
    assert second.fingerprint() == first.fingerprint()


def test_unknown_fields_in_identity_json_are_ignored(tmp_path: Path) -> None:
    first = load_or_create_identity(tmp_path)
    identity_path = tmp_path / "identity.json"
    data = json.loads(identity_path.read_text(encoding="utf-8"))
    data["some_future_field"] = {"nested": "value"}
    identity_path.write_text(json.dumps(data), encoding="utf-8")

    second = load_or_create_identity(tmp_path)
    assert second.device_id == first.device_id


def test_corrupt_identity_json_is_quarantined_and_replaced(tmp_path: Path) -> None:
    first = load_or_create_identity(tmp_path)
    identity_path = tmp_path / "identity.json"
    identity_path.write_text("not valid json at all {{{", encoding="utf-8")

    second = load_or_create_identity(tmp_path)

    assert (tmp_path / "identity.json.bak").exists()
    assert (tmp_path / "identity_key.pem.bak").exists()
    assert second.device_id != first.device_id  # a fresh identity was created
    assert is_valid_device_id(second.device_id)


def test_corrupt_identity_key_pem_is_quarantined_and_replaced(tmp_path: Path) -> None:
    load_or_create_identity(tmp_path)
    key_path = tmp_path / "identity_key.pem"
    key_path.write_bytes(b"not a valid pem key")

    second = load_or_create_identity(tmp_path)

    assert (tmp_path / "identity.json.bak").exists()
    assert (tmp_path / "identity_key.pem.bak").exists()
    assert is_valid_device_id(second.device_id)


def test_wrong_format_version_is_quarantined_and_replaced(tmp_path: Path) -> None:
    load_or_create_identity(tmp_path)
    identity_path = tmp_path / "identity.json"
    data = json.loads(identity_path.read_text(encoding="utf-8"))
    data["format_version"] = 999
    identity_path.write_text(json.dumps(data), encoding="utf-8")

    second = load_or_create_identity(tmp_path)

    assert (tmp_path / "identity.json.bak").exists()
    assert is_valid_device_id(second.device_id)


def test_non_ed25519_key_is_quarantined_and_replaced(tmp_path: Path) -> None:
    load_or_create_identity(tmp_path)
    key_path = tmp_path / "identity_key.pem"
    # A structurally valid PEM private key, but the wrong algorithm -
    # load_pem_private_key() will happily parse it; the isinstance() check
    # in _try_load() is what has to catch this.
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path.write_bytes(rsa_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))

    second = load_or_create_identity(tmp_path)

    assert (tmp_path / "identity_key.pem.bak").exists()
    assert is_valid_device_id(second.device_id)


def test_is_valid_device_id_rejects_bad_formats() -> None:
    assert is_valid_device_id("482915637")
    assert not is_valid_device_id("082915637")  # leading zero
    assert not is_valid_device_id("12345678")  # only 8 digits
    assert not is_valid_device_id("1234567890")  # 10 digits
    assert not is_valid_device_id("48291563A")  # not all digits
    assert not is_valid_device_id("")
