# =====================================================================
#  KDDesk - bump the application version (project plan, stage 8Д.2)
# =====================================================================
#  Usage (from client/):
#    .\bump-version.ps1 patch    # 1.3.0 -> 1.3.1
#    .\bump-version.ps1 minor    # 1.3.1 -> 1.4.0   (patch reset to 0)
#    .\bump-version.ps1 major    # 1.4.0 -> 2.0.0   (minor and patch reset)
#
#  What the digits mean here (not quite classic semver):
#    Z / patch  bug fixes, updating is optional
#    Y / minor  something important, users should update
#    X / major  protocol break - builds with different X do not connect
#  release.ps1 derives min_supported_version from exactly this, so the
#  choice of digit is a decision about other people's machines, not
#  bookkeeping.
#
#  Edits three files and stops: app/version.py, pyproject.toml (the two
#  must never drift - tests/test_version.py enforces it) and a new empty
#  section at the top of ../CHANGELOG.md. Does NOT commit, tag or build.
#
#  NOTE: intentionally ASCII-only in code/comments so it runs regardless
#  of PowerShell's console codepage. Russian text goes through -Encoding.
# =====================================================================

param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('major', 'minor', 'patch')]
    [string]$Part
)

$OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# All three files are UTF-8 without BOM. PowerShell 5.1's Get-Content
# defaults to the system ANSI codepage, which silently mangles every
# Russian character in CHANGELOG.md and in the comments of pyproject.toml
# on the read, long before anything is written back - so reads and writes
# both go through explicit UTF-8-without-BOM here.
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)
function Read-Utf8  ($path)       { [System.IO.File]::ReadAllText($path, $Utf8NoBom) }
function Write-Utf8 ($path, $text) { [System.IO.File]::WriteAllText($path, $text, $Utf8NoBom) }

function Write-Step ($msg) { Write-Host "`n=== $msg ===" -ForegroundColor Cyan }
function Write-Ok   ($msg) { Write-Host "  OK: $msg" -ForegroundColor Green }
function Fail       ($msg) { Write-Host "`nERROR: $msg" -ForegroundColor Red; exit 1 }

$ClientDir     = $PSScriptRoot
$VersionFile   = Join-Path $ClientDir 'app\version.py'
$PyprojectFile = Join-Path $ClientDir 'pyproject.toml'
$ChangelogFile = Join-Path (Split-Path $ClientDir -Parent) 'CHANGELOG.md'

foreach ($path in @($VersionFile, $PyprojectFile, $ChangelogFile)) {
    if (-not (Test-Path $path)) { Fail "ne nayden fayl: $path" }
}

# ---- 1. Read the current version ------------------------------------
Write-Step 'Tekushchaya versiya'

$versionText = Read-Utf8 $VersionFile
$versionMatch = [regex]::Match($versionText, '__version__:\s*str\s*=\s*"(\d+)\.(\d+)\.(\d+)"')
if (-not $versionMatch.Success) {
    Fail "v app\version.py ne nayden __version__ vida X.Y.Z"
}

$major = [int]$versionMatch.Groups[1].Value
$minor = [int]$versionMatch.Groups[2].Value
$patch = [int]$versionMatch.Groups[3].Value
$oldVersion = "$major.$minor.$patch"

$pyprojectText = Read-Utf8 $PyprojectFile
$pyprojectMatch = [regex]::Match($pyprojectText, '(?m)^version\s*=\s*"(\d+\.\d+\.\d+)"')
if (-not $pyprojectMatch.Success) { Fail "v pyproject.toml ne naydena stroka version" }
if ($pyprojectMatch.Groups[1].Value -ne $oldVersion) {
    Fail ("version.py ($oldVersion) i pyproject.toml (" + $pyprojectMatch.Groups[1].Value +
          ") uzhe razoshlis - pochini vruchnuyu pered podyemom")
}
Write-Ok $oldVersion

# ---- 2. Compute the new one -----------------------------------------
switch ($Part) {
    'major' { $major += 1; $minor = 0; $patch = 0 }
    'minor' { $minor += 1; $patch = 0 }
    'patch' { $patch += 1 }
}
$newVersion = "$major.$minor.$patch"

# ---- 3. Rewrite version.py and pyproject.toml -----------------------
Write-Step 'Pravka faylov'

$versionText = $versionText -replace '(__version__:\s*str\s*=\s*")\d+\.\d+\.\d+(")', "`${1}$newVersion`${2}"
Write-Utf8 $VersionFile $versionText
Write-Ok 'app\version.py'

# Only the [project] version, which is the first `version = "X.Y.Z"` line
# in the file - a plain -replace would also hit anything similar further
# down, so this is deliberately a single replacement.
$pyprojectRegex = [regex]'(?m)^version\s*=\s*"\d+\.\d+\.\d+"'
$pyprojectText = $pyprojectRegex.Replace($pyprojectText, "version = `"$newVersion`"", 1)
Write-Utf8 $PyprojectFile $pyprojectText
Write-Ok 'pyproject.toml'

# ---- 4. New CHANGELOG section ---------------------------------------
$today = (Get-Date).ToString('yyyy-MM-dd')
$changelogText = Read-Utf8 $ChangelogFile

# LF, matching the rest of the file; [char]0x2014 is the em dash the
# section headings use (written as a code point so this file stays ASCII).
$stub = "## $newVersion " + [char]0x2014 + " $today`n`n" +
        "TODO: opisat izmeneniya dlya polzovatelya odnoy-dvumya frazami`n`n"

# Insert above the topmost existing section, or append if there is none.
$firstSection = [regex]::Match($changelogText, '(?m)^## \d+\.\d+\.\d+')
if ($firstSection.Success) {
    $changelogText = $changelogText.Insert($firstSection.Index, $stub)
}
else {
    $changelogText = $changelogText.TrimEnd() + "`n`n" + $stub
}
Write-Utf8 $ChangelogFile $changelogText
Write-Ok 'CHANGELOG.md (dobavlena zagotovka sektsii)'

# ---- 5. What now ----------------------------------------------------
Write-Host ''
Write-Host "Versiya: $oldVersion -> $newVersion" -ForegroundColor Green
Write-Host ''
Write-Host 'Dalshe:' -ForegroundColor Yellow
Write-Host "  1. Zapolni sektsiyu $newVersion v CHANGELOG.md - eto tekst, kotoryy"
Write-Host '     polzovatel uvidit v bannere obnovleniya. Poka tam TODO,'
Write-Host '     release.ps1 otkazhetsya vykladyvat reliz.'
Write-Host '  2. uv run pytest tests/test_version.py'
Write-Host '  3. git commit'
Write-Host '  4. .\build.ps1'
Write-Host '  5. .\release.ps1'
