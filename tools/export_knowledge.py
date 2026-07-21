"""Prepares a flat, upload-ready copy of the files that belong in Project
knowledge on claude.ai (project plan, stage 7.0 - "Автоматизация обновления
Project knowledge").

Project knowledge itself has no API - files are still added by dragging
them into the browser by hand. This script only automates the *preparation*
step: reading tools/knowledge_manifest.txt (the single source of truth for
"what belongs in Project knowledge", kept in sync with the code per the
rule in PROJECT_PLAN.md) and copying every listed file into a flat
knowledge_export/ directory, encoding each file's repo-relative path into
its filename with "__" as the separator (e.g.
client/app/webrtc/signaling.py -> client__app__webrtc__signaling.py). This
is what actually fixes the problem that motivated this script: Project
knowledge is a flat namespace, so two same-named files from different
modules (signaling.py in both webrtc/ and elsewhere, track.py, etc.) used
to silently collide there with no way to tell which was which.

Usage (no dependencies - stdlib only, runs with any Python):
    uv run python tools/export_knowledge.py
    # or, from any module's venv, or a bare system Python:
    python tools/export_knowledge.py
"""

import argparse
import shutil
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_MANIFEST_PATH = _REPO_ROOT / "tools" / "knowledge_manifest.txt"
_EXPORT_DIR = _REPO_ROOT / "knowledge_export"


def _read_manifest(manifest_path: Path) -> list[str]:
    lines = manifest_path.read_text(encoding="utf-8").splitlines()
    return [
        line.strip()
        for line in lines
        if line.strip() and not line.strip().startswith("#")
    ]


def _flatten_name(relative_path: str) -> str:
    return relative_path.replace("/", "__").replace("\\", "__")


def export_knowledge(repo_root: Path, manifest_path: Path, export_dir: Path) -> int:
    relative_paths = _read_manifest(manifest_path)

    missing = [p for p in relative_paths if not (repo_root / p).is_file()]
    if missing:
        listed = "\n".join(f"  - {p}" for p in missing)
        raise FileNotFoundError(
            f"knowledge_manifest.txt lists {len(missing)} file(s) that don't exist "
            f"(the manifest is out of date - see PROJECT_PLAN.md's rule about keeping "
            f"it in sync with the code):\n{listed}"
        )

    if export_dir.exists():
        shutil.rmtree(export_dir)
    export_dir.mkdir(parents=True)

    for relative_path in relative_paths:
        source = repo_root / relative_path
        destination = export_dir / _flatten_name(relative_path)
        shutil.copyfile(source, destination)

    return len(relative_paths)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()

    try:
        count = export_knowledge(_REPO_ROOT, _MANIFEST_PATH, _EXPORT_DIR)
    except FileNotFoundError as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1

    print(f"Exported {count} files to {_EXPORT_DIR}")
    print("Открой knowledge_export/, выдели всё, перетащи в Project knowledge.")
    print("Перед этим удали там старые версии этих файлов.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
