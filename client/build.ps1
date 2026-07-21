# Builds the KDDesk GUI into a standalone .exe (project plan, stage 6Б).
#
# One command from a clean clone to dist/KDDesk/KDDesk.exe:
#     cd client
#     .\build.ps1
#
# "--extra windows" is not optional here: the plain `uv sync` a developer
# normally runs doesn't install dxcam (it's an optional extra - see
# pyproject.toml), and PyInstaller can only bundle what's actually
# installed in the venv it runs from. Forgetting this would silently ship
# an .exe stuck on the slower mss fallback (see app/capture/factory.py).

# Deliberately NOT using $ErrorActionPreference = "Stop": both uv and
# PyInstaller write routine progress info to stderr, and PowerShell 5.1
# treats any stderr line from a native command as a terminating error under
# that setting, even on exit code 0 - this would abort the script on
# completely successful runs. Checking $LASTEXITCODE after each step
# instead is the accurate way to detect a real failure here.

Write-Host "Syncing venv (with the 'windows' extra, for dxcam) ..."
uv sync --extra windows
if ($LASTEXITCODE -ne 0) {
    Write-Error "uv sync failed (exit code $LASTEXITCODE)"
    exit $LASTEXITCODE
}

Write-Host "Running PyInstaller ..."
uv run pyinstaller kddesk.spec --noconfirm
if ($LASTEXITCODE -ne 0) {
    Write-Error "PyInstaller failed (exit code $LASTEXITCODE)"
    exit $LASTEXITCODE
}

Write-Host "Build finished: dist\KDDesk\KDDesk.exe"
Write-Host "Run 'uv run python check_build.py' for an automated smoke test."
