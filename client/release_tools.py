"""Release tooling for the download site (project plan, stage 8Д.2).

Everything with actual logic in the release process lives here rather than
in ``release.ps1``: PowerShell can't do Ed25519, and it can't be unit
tested the way this can. ``release.ps1`` stays a thin wrapper around git,
ssh and scp, and calls into this for every decision.

Developer tooling - deliberately at the ``client/`` root, next to
``build.ps1`` and ``check_build.py``, and *not* inside ``app/``: none of
this ships inside the .exe. ``client/tests/`` reaches it because
``pyproject.toml`` puts ``client/`` on ``pythonpath``.

Every function above the CLI layer is pure - structures in, structures out,
no filesystem, no network, no clock. Reading files, hashing them, asking
the server anything: all of that happens in ``main()``. That split is what
makes the rotation and revoke rules testable, and those are the rules that
decide which files get deleted off a live server.

Every subcommand prints a single JSON object to stdout, which is what
``release.ps1`` parses via ``ConvertFrom-Json``.

Usage (from client/):
    uv run python release_tools.py --help
"""

import argparse
import base64
import hashlib
import html
import json
import os
import sys
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_pem_private_key,
)
from pydantic import BaseModel, ConfigDict
from update_manifest import (
    DOWNLOAD_BASE_URL,
    UpdateManifest,
    compare_versions,
    derive_min_supported,
    parse_version,
    sign_manifest,
)

REMOTE_DOWNLOAD_DIR = "/var/www/kddesk/download"
"""Server-side directory behind ``DOWNLOAD_BASE_URL`` (see the Caddy block
in deploy/DEPLOY.md). Kept next to the URL it corresponds to so the two
can't drift; ``release.ps1`` reads both from ``show-config``."""

MANIFEST_FILENAME = "version.json"
RELEASES_FILENAME = "releases.json"
INDEX_FILENAME = "index.html"
README_FILENAME = "README.txt"

RELEASES_FORMAT_VERSION = 1

KEEP_MINORS = 3
KEEP_PATCHES = 3
MAX_RELEASE_NOTES = 500

_ENV_RELEASE_KEY = "KDDESK_RELEASE_KEY"

_ROLLBACK_WARNING = (
    "Откат на версию ниже этой сбрасывает ID устройства и список доверенных "
    "устройств — доверие придётся выдавать заново с обеих сторон."
)
# Why that warning is not optional: app/identity.py:121 compares the stored
# identity.json's format_version for *exact* equality, so a file written by
# a newer build is treated as corrupt by an older one - quarantined to .bak,
# with a brand-new device identity generated in its place. The device ID
# changes. app/trust.py:92 does the same against the top of its supported
# range, so the trusted-devices list is emptied too. Forward-compatible
# reading is the right fix and is what those files do going forward;
# rolling *back* is simply not covered by it, and the only protection a
# user has is being told before they do it.


class ReleaseEntry(BaseModel):
    """One row of ``releases.json``.

    Rows are never removed - only the ``.exe`` is, by rotation or revoke,
    which flips ``file_present``. The release history has to stay readable
    after the binaries are gone.
    """

    model_config = ConfigDict(extra="forbid")

    version: str
    file: str
    sha256: str
    size: int
    released_at: str
    notes: str
    data_format_change: bool = False
    revoked: bool = False
    revoke_reason: str | None = None
    file_present: bool = True


class ReleasesFile(BaseModel):
    """``releases.json`` - the source of truth about release history.

    Not signed, unlike the manifest: no application ever reads this file and
    no decision on a user's machine depends on it. Only these scripts do.

    TODO(production): sign this too if a client-side UI listing available
    versions is ever added - at that point a tampered releases.json could
    point a user at something.
    """

    model_config = ConfigDict(extra="forbid")

    format_version: int = RELEASES_FORMAT_VERSION
    releases: list[ReleaseEntry] = []


@dataclass(frozen=True)
class RotationPlan:
    """Which versions keep their ``.exe`` and which lose it."""

    keep: tuple[str, ...]
    delete: tuple[str, ...]


@dataclass(frozen=True)
class ChangelogSection:
    version: str
    released_at: str
    notes: str


# --------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------


def installer_name(version: str) -> str:
    parse_version(version)  # reject anything that isn't X.Y.Z before it reaches a filename
    return f"KDDesk-Setup-{version}.exe"


def installer_url(version: str, base_url: str = DOWNLOAD_BASE_URL) -> str:
    return base_url.rstrip("/") + "/" + installer_name(version)


def sort_releases_desc(releases: list[ReleaseEntry]) -> list[ReleaseEntry]:
    return sorted(releases, key=lambda entry: parse_version(entry.version), reverse=True)


def newest_live_release(releases: list[ReleaseEntry]) -> ReleaseEntry:
    """Newest non-revoked release. Raises ValueError if there is none."""
    live = [entry for entry in releases if not entry.revoked]
    if not live:
        raise ValueError(
            "в releases.json не осталось ни одной неотозванной версии - "
            "манифест указывать не на что, ничего не изменено"
        )
    return sort_releases_desc(live)[0]


def plan_rotation(releases: list[ReleaseEntry]) -> RotationPlan:
    """Archive rotation: all majors, three minors each, three patches each.

    Majors are not capped - a major bump means the protocol changed and
    builds across majors don't talk to each other, so throwing away the
    last build of an old major would strand anyone still on it.

    Revoked releases drop out of these rules permanently: they are not
    candidates to keep (their file is already gone), and they must never
    become one again.
    """
    candidates = [entry for entry in releases if not entry.revoked]

    by_major: dict[int, list[ReleaseEntry]] = defaultdict(list)
    for entry in candidates:
        by_major[parse_version(entry.version)[0]].append(entry)

    keep: list[str] = []
    for major_entries in by_major.values():
        by_minor: dict[int, list[ReleaseEntry]] = defaultdict(list)
        for entry in major_entries:
            by_minor[parse_version(entry.version)[1]].append(entry)

        for minor in sorted(by_minor, reverse=True)[:KEEP_MINORS]:
            newest_patches = sort_releases_desc(by_minor[minor])[:KEEP_PATCHES]
            keep.extend(entry.version for entry in newest_patches)

    keep_set = set(keep)
    delete = [
        entry.version for entry in releases if entry.file_present and entry.version not in keep_set
    ]

    return RotationPlan(
        keep=tuple(sorted(keep_set, key=parse_version, reverse=True)),
        delete=tuple(sorted(delete, key=parse_version, reverse=True)),
    )


def apply_rotation(releases_file: ReleasesFile, delete_versions: tuple[str, ...]) -> ReleasesFile:
    """Marks the rotated-out versions as no longer having a file on disk."""
    doomed = set(delete_versions)
    return releases_file.model_copy(
        update={
            "releases": [
                entry.model_copy(update={"file_present": False})
                if entry.version in doomed
                else entry
                for entry in releases_file.releases
            ]
        }
    )


def add_release(releases_file: ReleasesFile, entry: ReleaseEntry) -> ReleasesFile:
    """Appends a new release row. Raises ValueError on a duplicate version."""
    if any(existing.version == entry.version for existing in releases_file.releases):
        raise ValueError(f"версия {entry.version} уже есть в releases.json")
    return releases_file.model_copy(update={"releases": [*releases_file.releases, entry]})


def apply_revoke(releases_file: ReleasesFile, target: str, reason: str) -> ReleasesFile:
    """Marks ``target`` revoked. ``target`` is ``X.Y.Z`` or a bare major.

    Raises ValueError if nothing matches, or if revoking would leave no
    non-revoked release at all - a revoke that empties the catalogue would
    leave the manifest pointing at nothing, and silently publishing a
    broken manifest is worse than refusing.
    """
    matches: Callable[[ReleaseEntry], bool]
    if "." in target:
        parse_version(target)
        matches = lambda entry: entry.version == target  # noqa: E731
    else:
        if not target.isdigit():
            raise ValueError(f"не версия X.Y.Z и не мажор: {target!r}")
        major = int(target)
        matches = lambda entry: parse_version(entry.version)[0] == major  # noqa: E731

    hit = [entry for entry in releases_file.releases if matches(entry) and not entry.revoked]
    if not hit:
        raise ValueError(f"нечего отзывать: под {target!r} нет неотозванных версий")

    updated = releases_file.model_copy(
        update={
            "releases": [
                entry.model_copy(
                    update={"revoked": True, "revoke_reason": reason, "file_present": False}
                )
                if matches(entry) and not entry.revoked
                else entry
                for entry in releases_file.releases
            ]
        }
    )
    newest_live_release(updated.releases)  # raises if nothing is left; nothing has been written yet
    return updated


def build_manifest(
    releases_file: ReleasesFile,
    min_supported: str,
    base_url: str = DOWNLOAD_BASE_URL,
) -> UpdateManifest:
    """Unsigned manifest pointing at the newest non-revoked release.

    "Newest non-revoked" rather than "newest": when the most recent release
    is the one being revoked, the manifest has to fall back to the previous
    good one, otherwise every client keeps being pointed at a build that no
    longer exists on the server.
    """
    target = newest_live_release(releases_file.releases)
    return UpdateManifest(
        version=target.version,
        url=installer_url(target.version, base_url),
        sha256=target.sha256,
        size=target.size,
        min_supported_version=min_supported,
        release_notes=target.notes,
    )


def top_changelog_section(text: str) -> ChangelogSection:
    """Parses the topmost ``## X.Y.Z — YYYY-MM-DD`` section of CHANGELOG.md.

    Notes are truncated to MAX_RELEASE_NOTES characters: this text is
    embedded in the signed manifest, downloaded by every installed copy
    every 30 minutes, and shown inside an update banner that has no room
    for an essay.
    """
    lines = text.splitlines()
    header_index: int | None = None
    version = ""
    released_at = ""

    for index, line in enumerate(lines):
        if not line.startswith("## "):
            continue
        heading = line[3:].strip()
        # Accept both the em dash the template writes and a plain hyphen,
        # since this file is edited by hand.
        for separator in ("—", "-"):
            head, sep, tail = heading.partition(separator)
            if not sep:
                continue
            try:
                parse_version(head.strip())
            except ValueError:
                continue
            version = head.strip()
            released_at = tail.strip()
            header_index = index
            break
        if header_index is not None:
            break

    if header_index is None:
        raise ValueError("в CHANGELOG.md нет ни одной секции вида '## X.Y.Z — ГГГГ-ММ-ДД'")

    body: list[str] = []
    for line in lines[header_index + 1 :]:
        if line.startswith("## "):
            break
        body.append(line)

    notes = "\n".join(body).strip()
    if len(notes) > MAX_RELEASE_NOTES:
        notes = notes[: MAX_RELEASE_NOTES - 1].rstrip() + "…"
    return ChangelogSection(version=version, released_at=released_at, notes=notes)


def format_size(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} МБ"


def _version_line_html(entry: ReleaseEntry, base_url: str) -> str:
    title = html.escape(entry.version)
    if entry.file_present and not entry.revoked:
        link = html.escape(installer_url(entry.version, base_url))
        heading = f'<a href="{link}">KDDesk {title}</a>'
    else:
        heading = f"KDDesk {title}"

    parts = [f"<h4>{heading}</h4>"]
    parts.append(
        f"<p class='meta'>{html.escape(entry.released_at)} · {html.escape(format_size(entry.size))}"
        f" · SHA256: <code>{html.escape(entry.sha256)}</code></p>"
    )
    if entry.notes:
        parts.append(f"<p class='notes'>{html.escape(entry.notes)}</p>")
    if entry.revoked:
        reason = html.escape(entry.revoke_reason or "причина не указана")
        parts.append(f"<p class='revoked'>Отозвано: {reason}. Установочный файл удалён.</p>")
    elif not entry.file_present:
        parts.append("<p class='meta'>Файл удалён при ротации архива, ссылки нет.</p>")
    if entry.data_format_change:
        parts.append(f"<p class='warning'>{html.escape(_ROLLBACK_WARNING)}</p>")
    return "\n".join(parts)


def render_index_html(releases_file: ReleasesFile, base_url: str = DOWNLOAD_BASE_URL) -> str:
    """Static page listing every release. No JS, no external resources.

    Shows *every* row, including those whose file rotation or a revoke has
    already deleted - they just have no link. That's the point of keeping
    the rows: someone who remembers running 1.1.0 can still see what it was
    and when it came out.
    """
    ordered = sort_releases_desc(releases_file.releases)
    # Only non-revoked ones headline the page - a revoked build at the top
    # of a download page is exactly the thing someone in a hurry installs.
    # It stays visible further down, in the full tree, with its reason.
    latest = [entry for entry in ordered if not entry.revoked][:3]

    out: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="ru">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        "<title>KDDesk — загрузка</title>",
        "<style>",
        "body{font-family:system-ui,Segoe UI,Arial,sans-serif;max-width:52rem;",
        "margin:2rem auto;padding:0 1rem;line-height:1.5;color:#222}",
        "h1{margin-bottom:.25rem} h2{margin-top:2.5rem;border-bottom:1px solid #ddd}",
        "h3{margin-top:1.5rem;color:#444} h4{margin:.75rem 0 .25rem}",
        ".meta{color:#666;font-size:.9rem;margin:.15rem 0}",
        ".notes{margin:.25rem 0}",
        ".revoked{color:#a00;font-weight:600;margin:.25rem 0}",
        ".warning{color:#a05000;font-weight:600;margin:.25rem 0}",
        ".entry{margin-left:1.5rem;padding-left:1rem;border-left:2px solid #eee}",
        "code{font-size:.8rem;word-break:break-all}",
        "</style>",
        "</head>",
        "<body>",
        "<h1>KDDesk</h1>",
        "<p>Программа удалённого доступа к рабочему столу. Ниже — установочные "
        "файлы для Windows.</p>",
    ]

    if latest:
        out.append("<h2>Последние версии</h2>")
        for entry in latest:
            out.append("<div class='entry'>")
            out.append(_version_line_html(entry, base_url))
            out.append("</div>")

    out.append("<h2>Все версии</h2>")
    if not ordered:
        out.append("<p>Пока не выпущено ни одной версии.</p>")

    by_major: dict[int, list[ReleaseEntry]] = defaultdict(list)
    for entry in ordered:
        by_major[parse_version(entry.version)[0]].append(entry)

    for major in sorted(by_major, reverse=True):
        out.append(f"<h2>Версии {major}.x</h2>")
        by_minor: dict[int, list[ReleaseEntry]] = defaultdict(list)
        for entry in by_major[major]:
            by_minor[parse_version(entry.version)[1]].append(entry)
        for minor in sorted(by_minor, reverse=True):
            out.append(f"<h3>{major}.{minor}.x</h3>")
            for entry in sort_releases_desc(by_minor[minor]):
                out.append("<div class='entry'>")
                out.append(_version_line_html(entry, base_url))
                out.append("</div>")

    out.append("<h2>Проверка загруженного файла</h2>")
    out.append(
        "<p>В PowerShell: <code>Get-FileHash .\\KDDesk-Setup-&lt;версия&gt;.exe "
        "-Algorithm SHA256</code> — результат должен совпасть с SHA256 выше.</p>"
    )
    out.append("</body>")
    out.append("</html>")
    return "\n".join(out) + "\n"


def render_readme_txt(releases_file: ReleasesFile) -> str:
    """Plain-text twin of the rollback warning, for whoever lands in the
    directory listing without going through index.html."""
    lines = [
        "KDDesk - установочные файлы",
        "===========================",
        "",
        "Список версий со ссылками, датами и контрольными суммами: index.html",
        "",
        "ВНИМАНИЕ: откат на более старую версию.",
        "",
        _ROLLBACK_WARNING,
        "",
        "Это относится к версиям, отмеченным на index.html как меняющие формат",
        "данных. Более старая сборка не понимает файлы, записанные более новой,",
        "считает их повреждёнными и заводит новую личность устройства: ID",
        "меняется, список доверенных устройств очищается, доверие придётся",
        "выдавать заново с обеих сторон. Обновление вперёд этой проблемы не",
        "имеет.",
        "",
        "Версии, меняющие формат данных:",
    ]

    changing = [
        entry for entry in sort_releases_desc(releases_file.releases) if entry.data_format_change
    ]
    if changing:
        lines.extend(f"  - {entry.version} ({entry.released_at})" for entry in changing)
    else:
        lines.append("  (пока таких нет)")

    revoked = [entry for entry in sort_releases_desc(releases_file.releases) if entry.revoked]
    if revoked:
        lines.extend(["", "Отозванные версии (устанавливать нельзя):"])
        lines.extend(
            f"  - {entry.version}: {entry.revoke_reason or 'причина не указана'}"
            for entry in revoked
        )

    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# I/O layer
# --------------------------------------------------------------------------


def release_key_path() -> Path:
    """Where the release private key lives.

    Overridable through KDDESK_RELEASE_KEY, mirroring app/config.py's
    handling of KDDESK_SERVER - mostly so tests and dry runs never touch
    the real key.
    """
    override = os.environ.get(_ENV_RELEASE_KEY)
    if override:
        return Path(override)
    return Path.home() / ".kddesk" / "release_key.pem"


def load_release_private_key(path: Path | None = None) -> Ed25519PrivateKey:
    path = path if path is not None else release_key_path()
    if not path.exists():
        raise SystemExit(
            f"Приватный ключ релиза не найден: {path}\n"
            f"Сгенерируй его один раз: uv run python gen_release_key.py\n"
            f"(или укажи другой путь через {_ENV_RELEASE_KEY})"
        )
    key = load_pem_private_key(path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit(f"{path} - не Ed25519-ключ")
    return key


def derive_public_key(private_key: Ed25519PrivateKey) -> str:
    """The base64 public key matching ``private_key``, in the same form
    ``client/app/update_keys.py`` stores (project plan, stage 8Д.1) - used
    by ``release.ps1`` to confirm the key it's about to sign with is one the
    client build actually trusts, before publishing a manifest no installed
    copy would ever accept."""
    public_bytes = private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return base64.b64encode(public_bytes).decode("ascii")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_releases(path: Path | None) -> ReleasesFile:
    if path is None or not path.exists():
        return ReleasesFile()
    return ReleasesFile.model_validate_json(path.read_text(encoding="utf-8"))


def load_manifest(path: Path | None) -> UpdateManifest | None:
    if path is None or not path.exists():
        return None
    return UpdateManifest.model_validate_json(path.read_text(encoding="utf-8"))


def write_json(path: Path, model: BaseModel) -> None:
    path.write_text(model.model_dump_json(indent=2) + "\n", encoding="utf-8")


def _emit(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


# --------------------------------------------------------------------------
# Subcommands
# --------------------------------------------------------------------------


def cmd_check_key(args: argparse.Namespace) -> int:
    """Confirms the release private key (about to sign a manifest) matches
    one of the public keys baked into the client build (project plan, stage
    8Д.1) - a mismatch here would produce a correctly-signed manifest that
    no installed copy of KDDesk would ever accept.

    Imports ``app.update_keys`` directly rather than parsing the file as
    text - this only ever runs from ``client/``, where ``app`` is already
    importable (same assumption every other subcommand in this file makes
    about ``update_manifest``).
    """
    from app.update_keys import TRUSTED_RELEASE_PUBLIC_KEYS

    public_key = derive_public_key(load_release_private_key(args.key))
    _emit(
        {
            "public_key": public_key,
            "in_trusted_keys": public_key in TRUSTED_RELEASE_PUBLIC_KEYS,
        }
    )
    return 0


def cmd_show_config(_args: argparse.Namespace) -> int:
    _emit(
        {
            "download_base_url": DOWNLOAD_BASE_URL,
            "remote_dir": REMOTE_DOWNLOAD_DIR,
            "manifest_filename": MANIFEST_FILENAME,
            "releases_filename": RELEASES_FILENAME,
            "index_filename": INDEX_FILENAME,
            "readme_filename": README_FILENAME,
            "release_key_path": str(release_key_path()),
        }
    )
    return 0


def cmd_plan(args: argparse.Namespace) -> int:
    releases_file = load_releases(args.releases)
    current = load_manifest(args.manifest)

    if current is not None and compare_versions(args.version, current.version) <= 0:
        raise SystemExit(
            f"версия {args.version} не больше уже опубликованной {current.version} - "
            "выкладка была бы откатом"
        )

    provisional = add_release(
        releases_file,
        ReleaseEntry(
            version=args.version,
            file=installer_name(args.version),
            sha256="",
            size=0,
            released_at=date.today().isoformat(),
            notes="",
        ),
    )
    rotation = plan_rotation(provisional.releases)

    _emit(
        {
            "new_version": args.version,
            "current_version": current.version if current else None,
            "min_supported_version": derive_min_supported(args.version, current),
            "installer_file": installer_name(args.version),
            "keep": list(rotation.keep),
            "delete_versions": list(rotation.delete),
            "delete_files": [installer_name(version) for version in rotation.delete],
        }
    )
    return 0


def cmd_update_releases(args: argparse.Namespace) -> int:
    releases_file = load_releases(args.releases)
    section = top_changelog_section(args.changelog.read_text(encoding="utf-8"))
    if section.version != args.version:
        raise SystemExit(
            f"верхняя секция CHANGELOG.md описывает {section.version}, "
            f"а выкладывается {args.version}"
        )
    if not section.notes:
        raise SystemExit(f"секция {args.version} в CHANGELOG.md пуста")
    if "TODO" in section.notes:
        raise SystemExit(f"секция {args.version} в CHANGELOG.md всё ещё содержит TODO")

    entry = ReleaseEntry(
        version=args.version,
        file=installer_name(args.version),
        sha256=sha256_file(args.exe),
        size=args.exe.stat().st_size,
        released_at=date.today().isoformat(),
        notes=section.notes,
        data_format_change=args.data_format_change,
    )
    updated = add_release(releases_file, entry)
    rotation = plan_rotation(updated.releases)
    updated = apply_rotation(updated, rotation.delete)
    write_json(args.out, updated)

    _emit(
        {
            "added": entry.version,
            "sha256": entry.sha256,
            "size": entry.size,
            "notes": entry.notes,
            "delete_versions": list(rotation.delete),
            "delete_files": [installer_name(version) for version in rotation.delete],
        }
    )
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    releases_file = load_releases(args.releases)
    before = {entry.version for entry in releases_file.releases if entry.revoked}
    updated = apply_revoke(releases_file, args.target, args.reason)
    revoked_now = [
        entry.version for entry in updated.releases if entry.revoked and entry.version not in before
    ]
    write_json(args.out, updated)

    _emit(
        {
            "revoked": revoked_now,
            "delete_files": [installer_name(version) for version in revoked_now],
            "newest_live": newest_live_release(updated.releases).version,
        }
    )
    return 0


def cmd_build_manifest(args: argparse.Namespace) -> int:
    releases_file = load_releases(args.releases)
    current = load_manifest(args.current)

    if args.min_mode == "publish":
        if args.publish_version is None:
            raise SystemExit("--min-mode publish требует --publish-version")
        min_supported = derive_min_supported(args.publish_version, current)
    elif args.min_mode == "newest-live":
        # Revoke path: force everyone off the revoked build. Without this a
        # revoke is cosmetic - the people who matter already have the bad
        # version installed, and deleting the file does nothing for them.
        min_supported = newest_live_release(releases_file.releases).version
    else:  # keep
        if current is None:
            raise SystemExit("--min-mode keep требует --current с существующим манифестом")
        min_supported = current.min_supported_version

    manifest = build_manifest(releases_file, min_supported)
    signed = sign_manifest(manifest, load_release_private_key(args.key))
    write_json(args.out, signed)

    _emit(
        {
            "version": signed.version,
            "url": signed.url,
            "sha256": signed.sha256,
            "size": signed.size,
            "min_supported_version": signed.min_supported_version,
            "release_notes": signed.release_notes,
            "signed": True,
            "out": str(args.out),
        }
    )
    return 0


def cmd_render_index(args: argparse.Namespace) -> int:
    releases_file = load_releases(args.releases)
    args.out_index.write_text(render_index_html(releases_file), encoding="utf-8")
    args.out_readme.write_text(render_readme_txt(releases_file), encoding="utf-8")
    _emit({"index": str(args.out_index), "readme": str(args.out_readme)})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)

    show_config = sub.add_parser("show-config", help="печатает адреса и имена файлов")
    show_config.set_defaults(func=cmd_show_config)

    check_key = sub.add_parser(
        "check-key", help="сверяет ключ релиза с TRUSTED_RELEASE_PUBLIC_KEYS клиента"
    )
    check_key.add_argument(
        "--key", type=Path, help=f"по умолчанию ${_ENV_RELEASE_KEY} или ~/.kddesk"
    )
    check_key.set_defaults(func=cmd_check_key)

    plan = sub.add_parser("plan", help="что будет залито и что удалено")
    plan.add_argument("version")
    plan.add_argument("--releases", type=Path)
    plan.add_argument("--manifest", type=Path)
    plan.set_defaults(func=cmd_plan)

    update = sub.add_parser("update-releases", help="добавляет запись и применяет ротацию")
    update.add_argument("version")
    update.add_argument("--exe", type=Path, required=True)
    update.add_argument("--changelog", type=Path, required=True)
    update.add_argument("--releases", type=Path)
    update.add_argument("--out", type=Path, required=True)
    update.add_argument("--data-format-change", action="store_true")
    update.set_defaults(func=cmd_update_releases)

    revoke = sub.add_parser("revoke", help="помечает версию или мажор отозванными")
    revoke.add_argument("target", help="X.Y.Z или мажор X")
    revoke.add_argument("--reason", required=True)
    revoke.add_argument("--releases", type=Path, required=True)
    revoke.add_argument("--out", type=Path, required=True)
    revoke.set_defaults(func=cmd_revoke)

    manifest = sub.add_parser("build-manifest", help="собирает и подписывает version.json")
    manifest.add_argument("--releases", type=Path, required=True)
    manifest.add_argument("--current", type=Path, help="version.json, скачанный с сервера")
    manifest.add_argument("--out", type=Path, required=True)
    manifest.add_argument("--min-mode", choices=("publish", "newest-live", "keep"), required=True)
    manifest.add_argument("--publish-version")
    manifest.add_argument(
        "--key", type=Path, help=f"по умолчанию ${_ENV_RELEASE_KEY} или ~/.kddesk"
    )
    manifest.set_defaults(func=cmd_build_manifest)

    index = sub.add_parser("render-index", help="генерирует index.html и README.txt")
    index.add_argument("--releases", type=Path, required=True)
    index.add_argument("--out-index", type=Path, required=True)
    index.add_argument("--out-readme", type=Path, required=True)
    index.set_defaults(func=cmd_render_index)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result: int = args.func(args)
    except ValueError as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 1
    return result


if __name__ == "__main__":
    raise SystemExit(main())
