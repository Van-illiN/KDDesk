"""Tests for app/updater.py (project plan, stage 8Д.1).

No network, no QApplication - every network-shaped function takes an
injected callable instead. Every key used here is generated inside the
test - the real release key never comes near this file (same convention as
test_release_tools.py).
"""

import asyncio
import logging
import subprocess
import sys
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
    Updater,
    WatcherNotConfirmed,
    _watcher_script,
    check_for_update,
    check_update_pending_marker,
    clear_update_pending_marker,
    consume_install_result,
    download_installer,
    install_result_message,
    load_update_state,
    mark_tray_notified,
    wait_for_watcher_confirmation,
    write_update_pending_marker,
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


def test_download_installer_reports_increasing_progress_ending_at_full_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """project plan, stage 8Е: the progress bar's whole point is bytes going
    up, so the rate limiter must still let a call through once both enough
    time and enough percent have passed."""
    import hashlib

    payload = b"x" * 1000
    manifest = _manifest(
        sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
    )
    # 10 chunks of 100 bytes = 10 percentage points apart, with fake time
    # ticking forward well past the 200ms floor between each - nothing here
    # should get throttled away.
    fake_time = [0.0]

    def _tick() -> float:
        fake_time[0] += 1.0
        return fake_time[0]

    monkeypatch.setattr("app.updater.time.monotonic", _tick)

    calls: list[tuple[int, int]] = []
    chunks = [payload[i : i + 100] for i in range(0, len(payload), 100)]
    download_installer(
        lambda _url: iter(chunks), manifest, tmp_path, lambda r, t: calls.append((r, t))
    )

    assert len(calls) >= 2
    received_values = [c[0] for c in calls]
    assert received_values == sorted(received_values)
    assert calls[-1] == (1000, 1000)


def test_download_installer_final_progress_call_is_never_suppressed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Frozen time means the 200ms floor never clears, so every in-loop call
    except the first would normally be throttled away - the final call must
    still fire regardless."""
    import hashlib

    payload = b"y" * 1000
    manifest = _manifest(sha256=hashlib.sha256(payload).hexdigest(), size=len(payload))
    monkeypatch.setattr("app.updater.time.monotonic", lambda: 0.0)

    calls: list[tuple[int, int]] = []
    chunks = [payload[i : i + 100] for i in range(0, len(payload), 100)]
    download_installer(
        lambda _url: iter(chunks), manifest, tmp_path, lambda r, t: calls.append((r, t))
    )

    assert calls[-1] == (1000, 1000)


def test_download_installer_without_a_callback_is_unaffected(tmp_path: Path) -> None:
    import hashlib

    payload = b"z" * 100
    manifest = _manifest(sha256=hashlib.sha256(payload).hexdigest(), size=len(payload))

    path = download_installer(lambda _url: iter([payload]), manifest, tmp_path)

    assert path.read_bytes() == payload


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


def test_consume_install_result_cleans_up_a_leftover_installer_with_no_marker(
    tmp_path: Path,
) -> None:
    """Project plan, stage 8Д.3: a crash between download and watcher spawn
    (or a watcher that died before writing anything) used to leave the
    ~120 MB installer in %TEMP% forever, because the old code returned
    before ever reaching rmtree when no marker was present."""
    update_dir = tmp_path / "KDDesk-update"
    update_dir.mkdir()
    (update_dir / "KDDesk-Setup-1.3.0.exe").write_bytes(b"orphaned installer, no marker")

    result = consume_install_result(update_dir)

    assert result is None
    assert not update_dir.exists()


def test_consume_install_result_logs_trace_lines_and_removes_them(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    update_dir = tmp_path / "KDDesk-update"
    _write_marker(update_dir, "0")
    (update_dir / "trace.txt").write_text(
        "[wait] start\n[wait] exited after 3 iterations\n", encoding="utf-8"
    )

    with caplog.at_level(logging.INFO):
        result = consume_install_result(update_dir)

    assert result == InstallSucceeded()
    assert not update_dir.exists()
    assert "watcher trace: [wait] start" in caplog.text
    assert "watcher trace: [wait] exited after 3 iterations" in caplog.text


# --- _watcher_script: the echo/fd-redirect bugfix --------------------------


def test_watcher_script_wraps_marker_writes_in_parens() -> None:
    """`echo %RC%>` is misparsed by cmd.exe: a bare digit right before `>`
    is a file-descriptor number, not text, so a numeric exit code never
    made it into install_result.txt (project plan, stage 8Д.3 - found via
    a live acceptance run where the marker came back empty). Wrapping in
    parens puts a `)` before `>`, which cmd.exe can't mistake for an fd."""
    script = _watcher_script(
        own_pid=1234,
        installer_path=Path("C:/tmp/KDDesk-Setup-1.3.2.exe"),
        sha256="a" * 64,
        current_exe_path=Path("C:/Program Files/KDDesk/KDDesk.exe"),
        update_dir=Path("C:/tmp/KDDesk-update"),
    )
    assert '(echo %RC%)> "' in script
    assert '(echo HASHFAIL)> "' in script
    assert '(echo TIMEOUT)> "' in script
    # The unparenthesized, buggy form must not appear anywhere.
    assert "echo %RC%>" not in script.replace("(echo %RC%)>", "")


@pytest.mark.skipif(sys.platform != "win32", reason="runs the generated script through cmd.exe")
@pytest.mark.parametrize(
    ("exit_code", "expected_marker"),
    [(0, "0"), (1223, "1223"), (1, "1")],
)
def test_watcher_script_marker_write_round_trips_through_cmd(
    tmp_path: Path, exit_code: int, expected_marker: str
) -> None:
    """Runs the exact marker-writing lines _watcher_script generates
    through a real cmd.exe, proving the parenthesized form (unlike the
    original `echo %RC%>`) actually writes the numeric code to disk."""
    marker = tmp_path / "install_result.txt"
    script = tmp_path / "probe.bat"
    script.write_text(f'set RC={exit_code}\n(echo %RC%)> "{marker}"\n', encoding="utf-8")

    subprocess.run(["cmd", "/d", "/c", str(script)], check=True, timeout=10)

    assert marker.read_text(encoding="utf-8").strip() == expected_marker


# --- cross-restart "update pending" marker ----------------------------------


def test_write_and_check_update_pending_marker_reports_a_stale_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.updater.update_pending_marker_path", lambda: tmp_path / "marker.json")

    write_update_pending_marker("1.3.2")

    assert check_update_pending_marker("1.3.1") == "1.3.2"


def test_check_update_pending_marker_is_none_once_versions_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.updater.update_pending_marker_path", lambda: tmp_path / "marker.json")

    write_update_pending_marker("1.3.2")

    assert check_update_pending_marker("1.3.2") is None


def test_check_update_pending_marker_consumes_the_marker_either_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "marker.json"
    monkeypatch.setattr("app.updater.update_pending_marker_path", lambda: path)

    write_update_pending_marker("1.3.2")
    check_update_pending_marker("1.3.1")

    assert not path.exists()


def test_check_update_pending_marker_is_none_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.updater.update_pending_marker_path", lambda: tmp_path / "marker.json")

    assert check_update_pending_marker("1.3.2") is None


def test_clear_update_pending_marker_is_a_no_op_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.updater.update_pending_marker_path", lambda: tmp_path / "marker.json")

    clear_update_pending_marker()  # must not raise


# --- watcher launch confirmation --------------------------------------------


def test_wait_for_watcher_confirmation_true_once_trace_appears(tmp_path: Path) -> None:
    async def _run() -> bool:
        (tmp_path / "trace.txt").write_text("[wait] start\n", encoding="utf-8")
        return await wait_for_watcher_confirmation(tmp_path, timeout=1.0)

    assert asyncio.run(_run()) is True


def test_wait_for_watcher_confirmation_false_when_trace_never_appears(tmp_path: Path) -> None:
    async def _run() -> bool:
        return await wait_for_watcher_confirmation(tmp_path, timeout=0.2)

    assert asyncio.run(_run()) is False


def test_spawn_watcher_clears_pending_marker_and_raises_when_popen_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker_path = tmp_path / "marker.json"
    monkeypatch.setattr("app.updater.update_pending_marker_path", lambda: marker_path)

    def _boom(*_args: object, **_kwargs: object) -> Path:
        raise OSError("Popen failed")

    monkeypatch.setattr("app.updater.spawn_update_watcher", _boom)

    updater = Updater("1.3.1", [])
    with pytest.raises(OSError):
        asyncio.run(updater.spawn_watcher(tmp_path / "installer.exe", "a" * 64, "1.3.2"))

    assert not marker_path.exists()


def test_spawn_watcher_clears_pending_marker_and_raises_when_watcher_never_confirms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Project plan, stage 8Д.3: quit()ing on an unconfirmed watcher is
    exactly the incident this guards against - Popen succeeding is not
    proof the detached cmd.exe actually started running."""
    marker_path = tmp_path / "marker.json"
    monkeypatch.setattr("app.updater.update_pending_marker_path", lambda: marker_path)

    update_dir = tmp_path / "KDDesk-update"
    update_dir.mkdir()

    def _fake_spawn(*_args: object, **_kwargs: object) -> Path:
        return update_dir  # Popen "succeeds", but never writes trace.txt

    monkeypatch.setattr("app.updater.spawn_update_watcher", _fake_spawn)
    monkeypatch.setattr("app.updater._WATCHER_CONFIRM_TIMEOUT", 0.2)

    updater = Updater("1.3.1", [])
    with pytest.raises(WatcherNotConfirmed):
        asyncio.run(updater.spawn_watcher(tmp_path / "installer.exe", "a" * 64, "1.3.2"))

    assert not marker_path.exists()
