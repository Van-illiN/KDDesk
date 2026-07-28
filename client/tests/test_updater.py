"""Tests for app/updater.py (project plan, stage 8Д.1).

No network, no QApplication - every network-shaped function takes an
injected callable instead. Every key used here is generated inside the
test - the real release key never comes near this file (same convention as
test_release_tools.py).
"""

import logging
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from update_manifest import UpdateManifest, sign_manifest

from app.updater import (
    InstallCancelled,
    InstallFailed,
    InstallHashMismatch,
    InstallSucceeded,
    InstallTimedOut,
    NoUpdate,
    UnsupportedFormat,
    UpdateAvailable,
    UpdateDownloadError,
    check_for_update,
    consume_install_result,
    download_installer,
    install_result_message,
    load_update_state,
    mark_tray_notified,
)

_MANIFEST_FIELDS: dict[str, Any] = {
    "format_version": 1,
    "version": "1.3.0",
    "url": "https://kddesk.su/download/KDDesk-Setup-1.3.0.exe",
    "sha256": "a" * 64,
    "size": 1000,
    "min_supported_version": "1.3.0",
    "release_notes": "Заметки.",
}


def _manifest(**overrides: Any) -> UpdateManifest:
    return UpdateManifest(**{**_MANIFEST_FIELDS, **overrides})


def _keypair() -> tuple[Ed25519PrivateKey, Ed25519PublicKey]:
    private_key = Ed25519PrivateKey.generate()
    return private_key, private_key.public_key()


def _signed_json(manifest: UpdateManifest, private_key: Ed25519PrivateKey) -> bytes:
    return sign_manifest(manifest, private_key).model_dump_json().encode("utf-8")


# --- check_for_update -----------------------------------------------------


def test_rejects_a_manifest_with_a_bad_signature() -> None:
    private_key, _ = _keypair()
    _, other_public = _keypair()
    raw = _signed_json(_manifest(), private_key)

    outcome = check_for_update(lambda: raw, "1.2.0", None, [other_public])

    assert outcome == NoUpdate()


def test_accepts_a_signature_from_the_second_key_in_the_tuple() -> None:
    private_key, public_key = _keypair()
    _, unrelated_public = _keypair()
    raw = _signed_json(_manifest(), private_key)

    outcome = check_for_update(lambda: raw, "1.2.0", None, [unrelated_public, public_key])

    assert isinstance(outcome, UpdateAvailable)
    assert outcome.manifest.version == "1.3.0"


def test_unfamiliar_format_version_is_reported_without_checking_the_signature() -> None:
    raw = b'{"format_version": 999, "garbage": true}'

    outcome = check_for_update(lambda: raw, "1.2.0", None, [])

    assert outcome == UnsupportedFormat()


@pytest.mark.parametrize(
    ("own_version", "manifest_version", "expect_update"),
    [
        ("1.2.0", "1.1.0", False),  # server version older
        ("1.2.0", "1.2.0", False),  # same version
        ("1.2.0", "1.3.0", True),  # server version newer
    ],
)
def test_compares_own_version_against_the_manifest(
    own_version: str, manifest_version: str, expect_update: bool
) -> None:
    private_key, public_key = _keypair()
    raw = _signed_json(
        _manifest(version=manifest_version, min_supported_version=manifest_version), private_key
    )

    outcome = check_for_update(lambda: raw, own_version, None, [public_key])

    assert isinstance(outcome, UpdateAvailable) == expect_update


def test_below_min_supported_version_disallows_later_even_when_deferred() -> None:
    private_key, public_key = _keypair()
    raw = _signed_json(_manifest(min_supported_version="1.3.0"), private_key)

    outcome = check_for_update(lambda: raw, "1.2.0", "1.3.0", [public_key])

    assert isinstance(outcome, UpdateAvailable)
    assert outcome.allow_later is False


def test_deferred_version_suppresses_the_same_update() -> None:
    private_key, public_key = _keypair()
    raw = _signed_json(_manifest(version="1.3.0", min_supported_version="1.2.0"), private_key)

    outcome = check_for_update(lambda: raw, "1.2.0", "1.3.0", [public_key])

    assert outcome == NoUpdate()


def test_deferred_version_does_not_suppress_a_newer_update() -> None:
    private_key, public_key = _keypair()
    raw = _signed_json(_manifest(version="1.4.0", min_supported_version="1.2.0"), private_key)

    outcome = check_for_update(lambda: raw, "1.2.0", "1.3.0", [public_key])

    assert isinstance(outcome, UpdateAvailable)
    assert outcome.manifest.version == "1.4.0"


def test_url_on_a_different_origin_is_rejected_like_a_bad_signature(
    caplog: pytest.LogCaptureFixture,
) -> None:
    private_key, public_key = _keypair()
    raw = _signed_json(_manifest(url="https://evil.example/KDDesk-Setup-1.3.0.exe"), private_key)

    with caplog.at_level(logging.ERROR):
        outcome = check_for_update(
            lambda: raw,
            "1.2.0",
            None,
            [public_key],
            download_base_url="https://kddesk.su/download/",
        )

    assert outcome == NoUpdate()
    assert "SECURITY EVENT" in caplog.text


def test_bad_signature_logs_a_security_event(caplog: pytest.LogCaptureFixture) -> None:
    private_key, _ = _keypair()
    _, other_public = _keypair()
    raw = _signed_json(_manifest(), private_key)

    with caplog.at_level(logging.ERROR):
        check_for_update(lambda: raw, "1.2.0", None, [other_public])

    assert "SECURITY EVENT" in caplog.text


def test_network_error_is_silent() -> None:
    def _fetch() -> bytes:
        raise OSError("no network")

    outcome = check_for_update(_fetch, "1.2.0", None, [])

    assert outcome == NoUpdate()


# --- download_installer ---------------------------------------------------


def test_download_installer_verifies_sha256(tmp_path: Path) -> None:
    payload = b"installer-bytes"
    import hashlib

    manifest = _manifest(
        url="https://kddesk.su/download/KDDesk-Setup-1.3.0.exe",
        sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
    )

    path = download_installer(lambda _url: iter([payload]), manifest, tmp_path)

    assert path.read_bytes() == payload


def test_download_installer_deletes_file_on_sha256_mismatch(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    manifest = _manifest(sha256="0" * 64, size=len(b"payload"))

    with caplog.at_level(logging.ERROR), pytest.raises(UpdateDownloadError):
        download_installer(lambda _url: iter([b"payload"]), manifest, tmp_path)

    assert not any(tmp_path.iterdir())
    assert "SECURITY EVENT" in caplog.text


def test_download_installer_aborts_when_stream_exceeds_declared_size(tmp_path: Path) -> None:
    manifest = _manifest(size=4)

    with pytest.raises(UpdateDownloadError):
        download_installer(lambda _url: iter([b"way too much data"]), manifest, tmp_path)

    assert not any(tmp_path.iterdir())


def test_download_installer_rejects_an_absurd_declared_size(tmp_path: Path) -> None:
    manifest = _manifest(size=10**12)

    with pytest.raises(UpdateDownloadError):
        download_installer(lambda _url: iter([b"x"]), manifest, tmp_path)


# --- update_state.json (notified_tray_version only) -----------------------


def test_load_update_state_defaults_when_no_file_exists(tmp_path: Path) -> None:
    state = load_update_state(tmp_path)
    assert state.notified_tray_version is None


def test_mark_tray_notified_persists_and_is_read_back(tmp_path: Path) -> None:
    mark_tray_notified(tmp_path, "1.3.0")
    assert load_update_state(tmp_path).notified_tray_version == "1.3.0"


def test_update_state_file_never_contains_a_deferred_version_field(tmp_path: Path) -> None:
    mark_tray_notified(tmp_path, "1.3.0")
    raw = (tmp_path / "update_state.json").read_text(encoding="utf-8")
    assert "deferred" not in raw.lower()


def test_corrupted_update_state_is_quarantined_and_reset(tmp_path: Path) -> None:
    path = tmp_path / "update_state.json"
    path.write_text("not json", encoding="utf-8")

    state = load_update_state(tmp_path)

    assert state.notified_tray_version is None
    assert path.with_name("update_state.json.bak").exists()


# --- consume_install_result -------------------------------------------------


def _write_marker(update_dir: Path, content: str) -> None:
    update_dir.mkdir(parents=True, exist_ok=True)
    (update_dir / "install_result.txt").write_text(content, encoding="utf-8")
    (update_dir / "KDDesk-Setup-1.3.0.exe").write_bytes(b"leftover installer")


def test_consume_install_result_returns_none_when_no_marker(tmp_path: Path) -> None:
    assert consume_install_result(tmp_path / "does-not-exist") is None


def test_consume_install_result_parses_success_and_cleans_up(tmp_path: Path) -> None:
    update_dir = tmp_path / "KDDesk-update"
    _write_marker(update_dir, "0")

    result = consume_install_result(update_dir)

    assert result == InstallSucceeded()
    assert not update_dir.exists()


def test_consume_install_result_tolerates_a_trailing_space_and_newline(tmp_path: Path) -> None:
    update_dir = tmp_path / "KDDesk-update"
    _write_marker(update_dir, "0 \n")

    assert consume_install_result(update_dir) == InstallSucceeded()


def test_consume_install_result_parses_hashfail_as_a_security_event(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    update_dir = tmp_path / "KDDesk-update"
    _write_marker(update_dir, "HASHFAIL")

    with caplog.at_level(logging.ERROR):
        result = consume_install_result(update_dir)

    assert result == InstallHashMismatch()
    assert "SECURITY EVENT" in caplog.text


def test_consume_install_result_parses_timeout_as_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    update_dir = tmp_path / "KDDesk-update"
    _write_marker(update_dir, "TIMEOUT")

    with caplog.at_level(logging.WARNING):
        result = consume_install_result(update_dir)

    assert result == InstallTimedOut()
    assert "SECURITY EVENT" not in caplog.text


def test_consume_install_result_parses_uac_cancel_code(tmp_path: Path) -> None:
    update_dir = tmp_path / "KDDesk-update"
    _write_marker(update_dir, "1223")

    assert consume_install_result(update_dir) == InstallCancelled()


def test_consume_install_result_parses_other_nonzero_code_as_failure(tmp_path: Path) -> None:
    update_dir = tmp_path / "KDDesk-update"
    _write_marker(update_dir, "5")

    assert consume_install_result(update_dir) == InstallFailed(code=5)


def test_install_result_message_is_none_for_success() -> None:
    assert install_result_message(InstallSucceeded()) is None


@pytest.mark.parametrize(
    "result",
    [InstallHashMismatch(), InstallTimedOut(), InstallCancelled(), InstallFailed(code=5)],
)
def test_install_result_message_is_non_empty_for_every_failure_case(
    result: InstallHashMismatch | InstallTimedOut | InstallCancelled | InstallFailed,
) -> None:
    message = install_result_message(result)
    assert message
    assert isinstance(message, str)


def test_consume_install_result_survives_a_directory_it_cannot_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    update_dir = tmp_path / "KDDesk-update"
    _write_marker(update_dir, "0")

    def _boom(_path: object) -> None:
        raise OSError("still locked")

    monkeypatch.setattr("app.updater.shutil.rmtree", _boom)

    result = consume_install_result(update_dir)

    assert result == InstallSucceeded()
    assert update_dir.exists()  # cleanup failed, but that must not raise
