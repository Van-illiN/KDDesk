"""Guards against app/version.py and pyproject.toml's own version drifting
apart (project plan, stage 8Г) - installer.iss/build.ps1 and the GUI's
start-screen label both trust app.version.__version__ as the single source
of truth; pyproject.toml's version exists for uv/hatchling and must agree.
"""

import tomllib
from pathlib import Path

from app.version import __version__

_PYPROJECT_PATH = Path(__file__).resolve().parents[1] / "pyproject.toml"


def test_version_matches_pyproject() -> None:
    data = tomllib.loads(_PYPROJECT_PATH.read_text(encoding="utf-8"))
    assert data["project"]["version"] == __version__
