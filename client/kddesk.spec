# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the KDDesk GUI client (project plan, stage 6Б).

Build with (from client/):
    uv run pyinstaller kddesk.spec
(or just client/build.ps1, which also makes sure the venv has the
"windows" extra - i.e. dxcam - synced in first.)

Scope: only app/gui (``python -m app.gui``) is packaged. The signaling
server is a separate deployment (see README.md) and isn't bundled here.
The console app.host/app.controller entry points are also NOT included in
the .exe - they stay a uv-only debug path (see README.md, "Упаковка в .exe
(этап 6Б)", for why).

onedir (not onefile): onefile re-extracts the whole payload (hundreds of MB
once PySide6 + av's FFmpeg DLLs + aiortc's crypto stack are in) to a fresh
temp directory on *every* launch, which is a slow cold start and also a
common trigger for antivirus false positives (self-extracting binaries look
suspicious to heuristic scanners). onedir starts instantly and is just as
easy to hand to a tester - zip the whole dist/KDDesk folder.
"""

from pathlib import Path

_CLIENT_DIR = Path(SPECPATH).resolve()
_SHARED_DIR = (_CLIENT_DIR / ".." / "shared").resolve()

# Project plan, stage 8Г: no icon has been designed yet (see client/assets/
# README.md) - both the .exe's own icon below and this datas= entry (so
# app/gui/tray.py's app_resource_path() lookup can find the same file at
# runtime, dev tree or frozen alike) degrade gracefully to "no icon" if the
# file simply isn't there yet, no code/config changes needed once it is.
_ICON_PATH = _CLIENT_DIR / "assets" / "kddesk.ico"
_icon_datas = [(str(_ICON_PATH), "assets")] if _ICON_PATH.exists() else []

# shared/protocol.py is a *bare* top-level module (not a package), pulled in
# as an editable path dependency (see client/pyproject.toml's
# [tool.uv.sources]) - uv wires it in via a .pth file that just appends
# this directory to sys.path, rather than installing a real distribution
# PyInstaller's Analysis would discover unassisted. Adding the directory to
# pathex makes PyInstaller's own import scanner look here too;
# hiddenimports=["protocol"] is a second, explicit guarantee it ends up in
# the build even if some import site isn't reachable by static analysis.
hiddenimports = [
    "protocol",
    # shared/update_manifest.py, same bare top-level arrangement. Nothing in
    # app/ imports it yet - app/updater.py, which will, arrives in stage
    # 8Д.1. Listed now because a hiddenimport that gets remembered at the
    # same time as the module is written is a hiddenimport that doesn't get
    # forgotten, and the failure mode otherwise is an .exe that builds fine
    # and can't check for updates.
    "update_manifest",
    # aiortc and its dependencies don't all ship their own PyInstaller hook
    # (unlike av/cryptography, which pyinstaller-hooks-contrib already
    # covers automatically - see the build report for what was actually
    # needed vs. already handled).
    "aiortc",
    "pylibsrtp",
    "pyee",
    "pyee.asyncio",
    # app/capture/factory.py and app/input/factory.py each pick one of two
    # implementations at runtime (sys.platform / whether an optional
    # package is installed). PyInstaller's static analysis follows both
    # `import` statements regardless, but this removes any doubt for the
    # branch not exercised by whatever machine happens to run the build.
    "mss",
    "dxcam",
    "pynput",
]

a = Analysis(
    ["app/gui/__main__.py"],
    pathex=[str(_CLIENT_DIR), str(_SHARED_DIR)],
    binaries=[],
    datas=_icon_datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # PySide6 ships many Qt modules this app never imports (only
        # QtCore/QtGui/QtWidgets, and QtNetwork as of project plan, stage
        # 8Е - QLocalServer/QLocalSocket, app/gui/single_instance_ipc.py -
        # are used anywhere in app/gui/) - excluding the rest keeps the
        # build meaningfully smaller and avoids bundling e.g. QtWebEngine's
        # Chromium payload for nothing.
        "PySide6.QtWebEngine",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "PySide6.QtQuick3D",
        "PySide6.QtMultimedia",
        "PySide6.QtMultimediaWidgets",
        "PySide6.QtPdf",
        "PySide6.QtPdfWidgets",
        "PySide6.QtBluetooth",
        "PySide6.QtSensors",
        "PySide6.QtPositioning",
        "PySide6.QtSql",
        "PySide6.QtTest",
        "PySide6.QtDesigner",
        "PySide6.QtHelp",
        "PySide6.QtCharts",
        "PySide6.QtDataVisualization",
        "PySide6.Qt3DCore",
        "PySide6.Qt3DRender",
        "PySide6.Qt3DInput",
        "PySide6.Qt3DLogic",
        "PySide6.Qt3DAnimation",
        "PySide6.Qt3DExtras",
        # pydantic/mypy.py (an optional mypy-plugin file pydantic ships)
        # does `import mypy` at module scope - PyInstaller's static
        # analysis follows that transitively since the app imports
        # pydantic for BaseModel, even though nothing at runtime ever
        # imports pydantic.mypy. mypy/mypyc is a ~900K dev-only dependency
        # that has no business in the frozen build; pytest/ruff are
        # excluded too on the same principle, though as of this build
        # neither actually gets pulled in (nothing imports them
        # transitively) - kept here so they can't silently sneak back in.
        "mypy",
        "mypyc",
        "pytest",
        "_pytest",
        "ruff",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="KDDesk",
    # Windowed: no console. This is exactly why app/logging_config.py
    # writes to a rotating file - a windowed .exe has no terminal a tester
    # could read logs from otherwise.
    console=False,
    icon=str(_ICON_PATH) if _ICON_PATH.exists() else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="KDDesk",
)
