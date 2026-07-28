"""Tests for release_tools.py and shared/update_manifest.py (stage 8Д.2).

These cover the two things in the release process that are expensive to get
wrong: the signature (a canonicalization mismatch shows up as "updates
silently stopped arriving", with nothing in any log) and the rotation/revoke
rules (they decide which files get deleted off a live server).

Every key used here is generated inside the test - the real release key
never comes near this file.
"""

import base64
import json
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError
from update_manifest import (
    UpdateManifest,
    canonical_bytes,
    compare_versions,
    derive_min_supported,
    parse_version,
    sign_manifest,
    verify_manifest,
)

from release_tools import (
    MAX_RELEASE_NOTES,
    ReleaseEntry,
    ReleasesFile,
    apply_revoke,
    build_manifest,
    newest_live_release,
    plan_rotation,
    render_index_html,
    top_changelog_section,
)

_MANIFEST_FIELDS: dict[str, Any] = {
    "format_version": 1,
    "version": "1.3.0",
    "url": "https://kddesk.su/download/KDDesk-Setup-1.3.0.exe",
    "sha256": "a" * 64,
    "size": 48123904,
    "min_supported_version": "1.3.0",
    "release_notes": "Исправлено зависание изображения.",
}


def _manifest(**overrides: Any) -> UpdateManifest:
    return UpdateManifest(**{**_MANIFEST_FIELDS, **overrides})


def _entry(version: str, **overrides: Any) -> ReleaseEntry:
    defaults: dict[str, Any] = {
        "version": version,
        "file": f"KDDesk-Setup-{version}.exe",
        "sha256": "b" * 64,
        "size": 1000,
        "released_at": "2026-07-27",
        "notes": f"Заметки к {version}.",
    }
    return ReleaseEntry(**{**defaults, **overrides})


def _releases(*versions: str) -> ReleasesFile:
    return ReleasesFile(releases=[_entry(version) for version in versions])


# --- canonicalization and signing ----------------------------------------


def test_canonical_bytes_ignores_key_order_of_the_input() -> None:
    forward = UpdateManifest(**_MANIFEST_FIELDS)
    shuffled = UpdateManifest(**dict(reversed(list(_MANIFEST_FIELDS.items()))))
    assert canonical_bytes(forward) == canonical_bytes(shuffled)


def test_canonical_bytes_excludes_the_signature_field() -> None:
    unsigned = _manifest()
    signed = _manifest(signature=base64.b64encode(b"x" * 64).decode("ascii"))
    assert canonical_bytes(unsigned) == canonical_bytes(signed)
    assert b"signature" not in canonical_bytes(signed)


def test_sign_then_verify_round_trip() -> None:
    key = Ed25519PrivateKey.generate()
    signed = sign_manifest(_manifest(), key)
    assert signed.signature is not None
    assert verify_manifest(signed, [key.public_key()])


def test_unsigned_manifest_does_not_verify() -> None:
    key = Ed25519PrivateKey.generate()
    assert not verify_manifest(_manifest(), [key.public_key()])


def test_signature_from_a_different_key_does_not_verify() -> None:
    signed = sign_manifest(_manifest(), Ed25519PrivateKey.generate())
    assert not verify_manifest(signed, [Ed25519PrivateKey.generate().public_key()])


@pytest.mark.parametrize(
    ("field", "tampered"),
    [
        ("format_version", 2),
        ("version", "1.3.1"),
        ("url", "https://evil.example/KDDesk-Setup-1.3.0.exe"),
        ("sha256", "c" * 64),
        ("size", 48123905),
        ("min_supported_version", "1.4.0"),
        ("release_notes", "Ничего страшного, ставьте."),
    ],
)
def test_tampering_with_any_field_breaks_the_signature(field: str, tampered: Any) -> None:
    key = Ed25519PrivateKey.generate()
    signed = sign_manifest(_manifest(), key)
    forged = signed.model_copy(update={field: tampered})
    assert not verify_manifest(forged, [key.public_key()])


def test_verify_accepts_a_key_that_is_not_first_in_the_list() -> None:
    # This is what makes key rotation possible: a release that trusts both
    # the old and the new key has to accept manifests signed by either.
    signing_key = Ed25519PrivateKey.generate()
    signed = sign_manifest(_manifest(), signing_key)
    trusted = [
        Ed25519PrivateKey.generate().public_key(),
        Ed25519PrivateKey.generate().public_key(),
        signing_key.public_key(),
    ]
    assert verify_manifest(signed, trusted)


def test_garbage_signature_is_rejected_without_raising() -> None:
    key = Ed25519PrivateKey.generate()
    assert not verify_manifest(_manifest(signature="not base64 at all!"), [key.public_key()])


def test_manifest_with_an_unknown_field_is_rejected_loudly() -> None:
    # extra="forbid": pydantic's default would drop the unknown field, and
    # canonical_bytes would then sign something different from what was
    # served - a signature mismatch with no trace of why.
    payload = {**_MANIFEST_FIELDS, "rollout_percentage": 50}
    with pytest.raises(ValidationError):
        UpdateManifest.model_validate(payload)
    with pytest.raises(ValidationError):
        UpdateManifest.model_validate_json(json.dumps(payload))


# --- version parsing ------------------------------------------------------


def test_parse_version_accepts_plain_x_y_z() -> None:
    assert parse_version("1.2.3") == (1, 2, 3)
    assert parse_version("10.0.11") == (10, 0, 11)


@pytest.mark.parametrize("value", ["1.2", "1.2.3.4", "1.2.x", "v1.2.3", "", "1.2.3 ", "01.2.3a"])
def test_parse_version_rejects_everything_else(value: str) -> None:
    with pytest.raises(ValueError):
        parse_version(value)


def test_compare_versions_is_numeric_not_lexicographic() -> None:
    assert compare_versions("1.10.0", "1.9.0") == 1
    assert compare_versions("1.9.0", "1.10.0") == -1
    assert compare_versions("2.0.0", "2.0.0") == 0


# --- derive_min_supported -------------------------------------------------


def test_min_supported_first_release_is_the_new_version() -> None:
    assert derive_min_supported("1.3.0", None) == "1.3.0"


def test_min_supported_major_bump_forces_everyone_to_upgrade() -> None:
    current = _manifest(version="1.9.0", min_supported_version="1.3.0")
    assert derive_min_supported("2.0.0", current) == "2.0.0"


def test_min_supported_minor_bump_forces_everyone_to_upgrade() -> None:
    current = _manifest(version="1.3.7", min_supported_version="1.3.0")
    assert derive_min_supported("1.4.0", current) == "1.4.0"


def test_min_supported_patch_bump_carries_the_server_value_over() -> None:
    # A bug-fix release must not retroactively turn into a forced upgrade.
    current = _manifest(version="1.3.0", min_supported_version="1.2.0")
    assert derive_min_supported("1.3.1", current) == "1.2.0"


# --- rotation -------------------------------------------------------------


def test_rotation_on_the_worked_example_deletes_exactly_one_file() -> None:
    releases = _releases(
        "1.0.0",
        "1.1.0",
        "1.1.1",
        "1.2.0",
        "2.0.0",
        "2.0.1",
        "2.1.0",
        "2.1.1",
        "2.1.2",
        "2.1.3",
        "2.2.0",
        "3.0.0",
    )
    plan = plan_rotation(releases.releases)

    # 3.x -> 3.0.0; 2.x -> 2.2.0 / 2.1.3 2.1.2 2.1.1 / 2.0.1 2.0.0;
    # 1.x -> 1.2.0 / 1.1.1 1.1.0 / 1.0.0. The fourth patch inside 2.1 is the
    # only thing that falls out.
    assert plan.delete == ("2.1.0",)
    assert "2.1.0" not in plan.keep
    assert len(plan.keep) == 11


def test_rotation_keeps_every_major() -> None:
    releases = _releases("1.0.0", "2.0.0", "3.0.0")
    plan = plan_rotation(releases.releases)
    assert plan.delete == ()
    assert set(plan.keep) == {"1.0.0", "2.0.0", "3.0.0"}


def test_rotation_drops_the_fourth_minor_within_a_major() -> None:
    releases = _releases("1.0.0", "1.1.0", "1.2.0", "1.3.0")
    plan = plan_rotation(releases.releases)
    assert plan.delete == ("1.0.0",)


def test_rotation_does_not_relist_a_file_that_is_already_gone() -> None:
    releases = ReleasesFile(
        releases=[_entry("1.0.0", file_present=False), _entry("1.1.0"), _entry("1.2.0")]
    )
    assert plan_rotation(releases.releases).delete == ()


def test_revoked_releases_never_come_back_into_the_rotation_plan() -> None:
    # 2.1.1 is revoked, so it is not one of the three patches 2.1 keeps -
    # 2.1.0 takes the freed slot instead of being deleted.
    releases = ReleasesFile(
        releases=[
            _entry("2.1.0"),
            _entry("2.1.1", revoked=True, revoke_reason="сломана проверка подписи"),
            _entry("2.1.2"),
            _entry("2.1.3"),
            _entry("2.1.4"),
        ]
    )
    plan = plan_rotation(releases.releases)
    assert "2.1.1" not in plan.keep
    assert set(plan.keep) == {"2.1.4", "2.1.3", "2.1.2"}
    assert set(plan.delete) == {"2.1.1", "2.1.0"}


# --- revoke ---------------------------------------------------------------


def test_revoking_the_newest_release_points_the_manifest_at_the_previous_one() -> None:
    releases = _releases("1.2.0", "1.3.0", "1.4.0")
    updated = apply_revoke(releases, "1.4.0", "критическая уязвимость")

    newest = newest_live_release(updated.releases)
    assert newest.version == "1.3.0"

    manifest = build_manifest(updated, min_supported=newest.version)
    assert manifest.version == "1.3.0"
    assert manifest.url.endswith("KDDesk-Setup-1.3.0.exe")
    assert manifest.sha256 == newest.sha256
    assert manifest.min_supported_version == "1.3.0"


def test_revoking_a_whole_major_marks_every_version_in_it() -> None:
    releases = _releases("1.0.0", "2.0.0", "2.1.0", "2.1.1")
    updated = apply_revoke(releases, "2", "протокол оказался несовместим")

    revoked = {entry.version for entry in updated.releases if entry.revoked}
    assert revoked == {"2.0.0", "2.1.0", "2.1.1"}
    assert all(not entry.file_present for entry in updated.releases if entry.revoked)
    assert newest_live_release(updated.releases).version == "1.0.0"


def test_revoking_everything_fails_and_changes_nothing() -> None:
    releases = _releases("1.0.0", "1.1.0")
    with pytest.raises(ValueError, match="неотозванной"):
        apply_revoke(releases, "1", "всё плохо")
    # apply_revoke is pure, so "nothing changed" means the input is intact -
    # the caller never gets a value to write, and release.ps1 never gets far
    # enough to touch the server.
    assert all(not entry.revoked for entry in releases.releases)
    assert all(entry.file_present for entry in releases.releases)


def test_revoking_something_that_does_not_exist_is_an_error() -> None:
    releases = _releases("1.0.0", "1.1.0")
    with pytest.raises(ValueError, match="нечего отзывать"):
        apply_revoke(releases, "9.9.9", "опечатка в номере")


def test_newest_live_release_on_an_empty_catalogue_is_an_error() -> None:
    with pytest.raises(ValueError, match="неотозванной"):
        newest_live_release([])


# --- CHANGELOG parsing ----------------------------------------------------


def test_top_changelog_section_takes_the_topmost_one() -> None:
    text = (
        "# Изменения\n\nВводный абзац.\n\n"
        "## 1.4.0 — 2026-08-01\n\nНовое в 1.4.0.\n\n"
        "## 1.3.0 — 2026-07-28\n\nСтарое в 1.3.0.\n"
    )
    section = top_changelog_section(text)
    assert section.version == "1.4.0"
    assert section.released_at == "2026-08-01"
    assert section.notes == "Новое в 1.4.0."


def test_top_changelog_section_truncates_long_notes() -> None:
    text = "## 1.4.0 — 2026-08-01\n\n" + "и" * (MAX_RELEASE_NOTES * 2) + "\n"
    section = top_changelog_section(text)
    assert len(section.notes) <= MAX_RELEASE_NOTES
    assert section.notes.endswith("…")


def test_top_changelog_section_without_any_section_is_an_error() -> None:
    with pytest.raises(ValueError, match="CHANGELOG"):
        top_changelog_section("# Изменения\n\nПока ничего не выпущено.\n")


def test_the_real_changelog_parses_and_matches_the_current_version() -> None:
    from pathlib import Path

    from app.version import __version__

    changelog = Path(__file__).resolve().parents[2] / "CHANGELOG.md"
    section = top_changelog_section(changelog.read_text(encoding="utf-8"))
    assert section.version == __version__
    assert section.notes
    assert "TODO" not in section.notes


# --- index.html -----------------------------------------------------------


def test_index_links_only_versions_whose_file_is_present() -> None:
    releases = ReleasesFile(
        releases=[
            _entry("1.2.0"),
            _entry("1.1.0", revoked=True, revoke_reason="утечка ключа"),
            _entry("1.0.0", file_present=False),
        ]
    )
    page = render_index_html(releases)

    assert "KDDesk-Setup-1.2.0.exe" in page
    assert "KDDesk-Setup-1.1.0.exe" not in page
    assert "KDDesk-Setup-1.0.0.exe" not in page
    # Gone from the links, still present as history.
    assert "1.1.0" in page and "1.0.0" in page
    assert "утечка ключа" in page
    assert "Отозвано" in page


def test_index_does_not_headline_a_revoked_release() -> None:
    releases = ReleasesFile(
        releases=[_entry("1.3.0", revoked=True, revoke_reason="утечка ключа"), _entry("1.2.0")]
    )
    page = render_index_html(releases)
    headline = page.split("<h2>Все версии</h2>")[0]
    assert "1.3.0" not in headline
    assert "1.2.0" in headline
    # ...but it is still in the history below.
    assert "1.3.0" in page


def test_index_warns_about_rollback_for_a_data_format_change() -> None:
    plain = render_index_html(_releases("1.2.0"))
    assert "сбрасывает ID устройства" not in plain

    flagged = render_index_html(ReleasesFile(releases=[_entry("1.2.0", data_format_change=True)]))
    assert "сбрасывает ID устройства" in flagged
    assert "список доверенных" in flagged


def test_index_escapes_text_coming_from_the_changelog() -> None:
    releases = ReleasesFile(releases=[_entry("1.2.0", notes="<script>alert(1)</script>")])
    page = render_index_html(releases)
    assert "<script>" not in page
    assert "&lt;script&gt;" in page
