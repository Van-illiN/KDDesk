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

# Project plan, stage 8Д.1: an empty TRUSTED_RELEASE_PUBLIC_KEYS means every
# signed manifest fails verification and the built .exe can never auto-update
# - checked here, at build time, not discovered later as "updates just don't
# arrive" on installed machines. A hard failure (not a warning), same
# severity as any other build-breaking check in this script.
Write-Host "Checking app/update_keys.TRUSTED_RELEASE_PUBLIC_KEYS is not empty ..."
$keyCount = (uv run python -c "from app.update_keys import TRUSTED_RELEASE_PUBLIC_KEYS; print(len(TRUSTED_RELEASE_PUBLIC_KEYS))").Trim()
if ($LASTEXITCODE -ne 0) {
    Write-Error "Could not import app.update_keys (exit code $LASTEXITCODE)"
    exit $LASTEXITCODE
}
if ($keyCount -eq "0") {
    Write-Error (
        "app/update_keys.py: TRUSTED_RELEASE_PUBLIC_KEYS is empty - this build would never " +
        "be able to verify a signed update manifest. Fill it in (see gen_release_key.py) " +
        "before building."
    )
    exit 1
}
Write-Host "OK ($keyCount key(s))"

# Project plan, stage 8Д.3: PyInstaller can't overwrite dist\KDDesk\KDDesk.exe
# while a running copy holds it open - it used to fail with a 30-line
# PermissionError: WinError 5 traceback instead of a message that says what
# to actually do about it.
$exePath = "dist\KDDesk\KDDesk.exe"
if (Test-Path $exePath) {
    $running = Get-Process -Name "KDDesk" -ErrorAction SilentlyContinue
    if ($running) {
        $pids = ($running | ForEach-Object { $_.Id }) -join ", "
        Write-Error "KDDesk.exe is running (PID $pids) - close it before building."
        exit 1
    }
}

Write-Host "Running PyInstaller ..."
uv run pyinstaller kddesk.spec --noconfirm
if ($LASTEXITCODE -ne 0) {
    Write-Error "PyInstaller failed (exit code $LASTEXITCODE)"
    exit $LASTEXITCODE
}

Write-Host "Build finished: dist\KDDesk\KDDesk.exe"
Write-Host "Run 'uv run python check_build.py' for an automated smoke test."

# --- Installer (project plan, stage 8Г) ---

$version = (uv run python -c "from app.version import __version__; print(__version__)").Trim()
Write-Host "Version: $version"

$redistDir = "installer\redist"
$redistPath = "$redistDir\VC_redist.x64.exe"
if (-not (Test-Path $redistPath)) {
    Write-Host "Downloading Visual C++ Redistributable (x64) ..."
    New-Item -ItemType Directory -Force -Path $redistDir | Out-Null
    try {
        Invoke-WebRequest -Uri "https://aka.ms/vs/17/release/vc_redist.x64.exe" -OutFile $redistPath
    } catch {
        Write-Error (
            "Failed to download the VC++ Redistributable. Download it yourself from " +
            "https://aka.ms/vs/17/release/vc_redist.x64.exe and save it as $redistPath, " +
            "then re-run this script."
        )
        exit 1
    }
}

$iscc = Get-Command "ISCC.exe" -ErrorAction SilentlyContinue
if (-not $iscc) {
    $candidates = @(
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
    )
    $found = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if ($found) {
        $iscc = $found
    }
}
if (-not $iscc) {
    Write-Error (
        "ISCC.exe (Inno Setup 6 command-line compiler) was not found. Install Inno Setup 6 " +
        "from https://jrsoftware.org/isdl.php (one-time setup, not part of this repo) and " +
        "re-run this script."
    )
    exit 1
}

Write-Host "Running Inno Setup ..."
$env:KDDESK_VERSION = $version
& $iscc installer.iss
if ($LASTEXITCODE -ne 0) {
    Write-Error "Inno Setup compilation failed (exit code $LASTEXITCODE)"
    exit $LASTEXITCODE
}

Write-Host "Installer finished: dist\KDDesk-Setup-$version.exe"

# Project plan, stage 8Д.3: "uv sync --extra windows" above can rewrite
# uv.lock to match pyproject.toml - if it did, release.ps1's git-clean check
# rejects the release until this is committed too. Surfaced here, right
# after a successful build, rather than as a surprise from release.ps1.
$lockDirty = & git status --porcelain -- uv.lock
if ($lockDirty) {
    Write-Host ""
    Write-Host "NOTE: uv.lock changed during this build. Commit it together with" -ForegroundColor Yellow
    Write-Host "app/version.py, pyproject.toml, and CHANGELOG.md before running release.ps1." -ForegroundColor Yellow
}
