# =====================================================================
#  KDDesk - publish a release to https://kddesk.su/download/
#  (project plan, stage 8Д.2)
# =====================================================================
#  Run from client/, AFTER .\build.ps1 has produced the installer.
#  Building and publishing are separate on purpose: a build can be
#  repeated, a publish is visible to every installed copy within 30
#  minutes and cannot be taken back.
#
#  Usage:
#    .\release.ps1 -DryRun               # show everything, touch nothing
#    .\release.ps1                       # publish dist\KDDesk-Setup-<ver>.exe
#    .\release.ps1 -DataFormatChange     # ...and flag it as changing stored data
#    .\release.ps1 -PushTag              # ...and push the git tag
#    .\release.ps1 -Revoke 2.1.0 -Reason "kriticheskaya uyazvimost"
#    .\release.ps1 -Revoke 2 -Reason "..." -KeepMinSupported
#
#  This script is deliberately thin. Every decision - which files rotate
#  out, what min_supported_version should be, what the manifest says and
#  its Ed25519 signature - lives in release_tools.py, where it is unit
#  tested (tests/test_release_tools.py). Here: git, ssh, scp.
#
#  Needs: ssh + scp in PATH, passwordless SSH key, and the release private
#  key (uv run python gen_release_key.py, once ever).
#
#  NOTE: intentionally ASCII-only in code/comments so it runs regardless
#  of PowerShell's console codepage.
# =====================================================================

[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$Force,
    [switch]$DataFormatChange,
    [string]$Revoke,
    [string]$Reason,
    [switch]$KeepMinSupported,
    [switch]$PushTag,
    [int]$MinFreeGb = 5
)

$OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Set-StrictMode -Version Latest
# NOT $ErrorActionPreference = 'Stop': uv and ssh write routine progress to
# stderr, and PowerShell 5.1 turns any stderr line from a native command
# into a terminating error under that setting even on exit code 0 (same
# reason build.ps1 avoids it). Exit codes are checked explicitly instead.

# ---- Server settings (EDIT IF NEEDED) -------------------------------
$SshTarget = 'root@kddesk.su'
# The download URL and the directory behind it are NOT repeated here -
# they come from release_tools.py show-config, so the address in the
# signed manifest and the upload target can never drift apart.

$ClientDir   = $PSScriptRoot
$RepoRoot    = Split-Path $ClientDir -Parent
$WorkDir     = Join-Path $env:TEMP 'kddesk-release'
$GuardedPaths = @(
    'shared/protocol.py',
    'client/app/webrtc/verification.py',
    'client/app/webrtc/host_session.py'
)

# Project plan, stage 8Д.3: a Niderlandy->Moskva handshake doesn't always
# fit inside 10s, and a connection that goes quiet for a while (large scp
# uploads, slow links) used to have nothing keeping it alive. Shared by
# every ssh/scp invocation below so none of them are exempt.
$SshOpts = @('-o', 'LogLevel=QUIET', '-o', 'ConnectTimeout=30', '-o', 'ServerAliveInterval=5')

# [Console]::Out.Flush() after Write-Host: without it, a step whose first
# real work is a native command (git/ssh/scp) can have its own stdout reach
# the console before this header does when output is captured/redirected -
# the "strazh razryada" VNIMANIE block used to appear with no "=== Proverka 7
# ===" above it because of exactly this ordering race.
function Write-Step ($msg) { Write-Host "`n=== $msg ===" -ForegroundColor Cyan; [Console]::Out.Flush() }
function Write-Ok   ($msg) { Write-Host "  OK: $msg" -ForegroundColor Green }
function Write-Skip ($msg) { Write-Host "  SKIP: $msg" -ForegroundColor DarkGray }
function Write-Plan ($msg) { Write-Host "  $msg" -ForegroundColor Yellow }
function Fail       ($msg) { Write-Host "`nERROR: $msg" -ForegroundColor Red; exit 1 }

function Invoke-Checked ($file, $arguments, $what) {
    & $file @arguments
    if ($LASTEXITCODE -ne 0) { Fail "$what (exit code $LASTEXITCODE)" }
}

# Runs release_tools.py and parses its single JSON object.
function Invoke-ReleaseTool ($arguments) {
    $stdout = & uv run python release_tools.py @arguments
    if ($LASTEXITCODE -ne 0) {
        Fail "release_tools.py $($arguments[0]) ne otrabotal (exit code $LASTEXITCODE)"
    }
    return ($stdout -join "`n") | ConvertFrom-Json
}

function Invoke-Ssh ($command, $what) {
    $output = & ssh @SshOpts $SshTarget $command
    if ($LASTEXITCODE -ne 0) { Fail "$what (exit code $LASTEXITCODE)" }
    return $output
}

# Only the installer upload gets retried - everything else in this script
# is instant, and only this one transfer (tens to ~150 MB) is long enough
# for a mid-transfer "Couldn't send packet: Broken pipe" to actually show up
# (the 1.3.2 release needed three scp attempts). Cleans up *.tmp in
# $RemoteDir before every attempt, not just after a failed one, so a partial
# upload never sits there as 70-120 MB of orphaned garbage - previously that
# needed manual cleanup on the server.
function Invoke-ScpInstallerWithRetry ($localPath, $remoteTmpPath, $maxAttempts = 3) {
    for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
        Invoke-Ssh "rm -f '$RemoteDir'/*.tmp" 'ochistka *.tmp na servere' | Out-Null
        & scp -q @SshOpts $localPath $remoteTmpPath
        if ($LASTEXITCODE -eq 0) { return }
        if ($attempt -eq $maxAttempts) {
            Fail "scp .exe: popytka $attempt iz $maxAttempts ne udalas (exit code $LASTEXITCODE)"
        }
        Write-Host "  scp .exe: popytka $attempt iz $maxAttempts ne udalas (exit code $LASTEXITCODE), povtor cherez 5 s..." -ForegroundColor Yellow
        Start-Sleep -Seconds 5
    }
}

if (-not (Test-Path (Join-Path $ClientDir 'release_tools.py'))) {
    Fail 'zapuskay iz client/ (ryadom dolzhen byt release_tools.py)'
}
Set-Location $ClientDir

if (Test-Path $WorkDir) { Remove-Item $WorkDir -Recurse -Force }
New-Item -ItemType Directory -Path $WorkDir | Out-Null

$IsRevokeMode = -not [string]::IsNullOrWhiteSpace($Revoke)
if ($IsRevokeMode -and [string]::IsNullOrWhiteSpace($Reason)) {
    Fail '-Revoke trebuet -Reason: prichina popadet v releases.json i na stranitsu zagruzki'
}

# ---- Config from release_tools.py -----------------------------------
Write-Step 'Konfiguratsiya'
$cfg = Invoke-ReleaseTool @('show-config')
$RemoteDir   = $cfg.remote_dir
$KeyPath     = $cfg.release_key_path
$RemoteMani  = "$RemoteDir/$($cfg.manifest_filename)"
$RemoteRel   = "$RemoteDir/$($cfg.releases_filename)"
Write-Ok "$($cfg.download_base_url) -> ${SshTarget}:$RemoteDir"

# ---- Release key (required in every mode) ---------------------------
if (-not (Test-Path $KeyPath)) {
    Fail ("privatnyy klyuch reliza ne nayden: $KeyPath`n" +
          '  Sgeneriruy odin raz: uv run python gen_release_key.py')
}
Write-Ok "klyuch reliza na meste: $KeyPath"

# This key is about to sign a manifest that every installed KDDesk will
# check against app/update_keys.TRUSTED_RELEASE_PUBLIC_KEYS - if it isn't
# in that tuple, the result is a correctly-signed manifest that no client
# build accepts, and "updates just don't arrive" with nothing pointing at
# why. Checked here, not just at build time (build.ps1 only confirms the
# tuple is non-empty, not that it holds *this* key).
$keyCheck = Invoke-ReleaseTool @('check-key')
if (-not $keyCheck.in_trusted_keys) {
    Fail ("klyuch reliza ne vhodit v TRUSTED_RELEASE_PUBLIC_KEYS sobiraemogo klienta`n" +
          "  publichnyy klyuch: $($keyCheck.public_key)`n" +
          '  Dobav ego v client/app/update_keys.py i peresoberi .exe pered vyklaidkoy.')
}
Write-Ok 'klyuch reliza vhodit v TRUSTED_RELEASE_PUBLIC_KEYS klienta'

# ---- Download the current server state -------------------------------
Write-Step 'Sostoyanie servera'

# Explicit reachability check first, separate from the directory check
# below (project plan, stage 8Д.3: these used to share one message - "net
# svyazi ili net kataloga" - and a live release run saw a plain connection
# drop reported three times in a row as "the directory doesn't exist",
# which sent someone off to recreate something that was already there).
# Without a reachability check at all, an unreachable VPS would also look
# exactly like "no version.json yet", i.e. a first release - and the run
# would go on computing a manifest against an empty history.
& ssh @SshOpts $SshTarget "true" | Out-Null
if ($LASTEXITCODE -ne 0) {
    Fail "net svyazi s serverom ${SshTarget}"
}
Write-Ok "$SshTarget dostupen"

& ssh @SshOpts $SshTarget "test -d '$RemoteDir'" | Out-Null
if ($LASTEXITCODE -ne 0) {
    Fail ("katalog $RemoteDir ne suschestvuet na ${SshTarget}`n" +
          '  Sozday ego odin raz - sm. deploy/DEPLOY.md, razdel 6A.')
}
Write-Ok "$RemoteDir na meste"

$LocalMani    = Join-Path $WorkDir 'version.json'
$LocalRel     = Join-Path $WorkDir 'releases.json'
$NewRel       = Join-Path $WorkDir 'releases.new.json'
$NewMani      = Join-Path $WorkDir 'version.new.json'
$NewIndex     = Join-Path $WorkDir 'index.html'
$NewReadme    = Join-Path $WorkDir 'README.txt'

& ssh @SshOpts $SshTarget "test -f '$RemoteMani'" | Out-Null
$HasRemoteManifest = ($LASTEXITCODE -eq 0)
if ($HasRemoteManifest) {
    Invoke-Checked 'scp' (@('-q') + $SshOpts + @("${SshTarget}:$RemoteMani", $LocalMani)) 'scp version.json'
    $remoteVersion = (Get-Content $LocalMani -Raw | ConvertFrom-Json).version
    Write-Ok "na servere seychas $remoteVersion"
}
else {
    Write-Ok 'version.json na servere net - eto pervyy reliz'
}

& ssh @SshOpts $SshTarget "test -f '$RemoteRel'" | Out-Null
if ($LASTEXITCODE -eq 0) {
    Invoke-Checked 'scp' (@('-q') + $SshOpts + @("${SshTarget}:$RemoteRel", $LocalRel)) 'scp releases.json'
}
else {
    Write-Ok 'releases.json na servere net - nachinaem istoriyu s nulya'
}

# =====================================================================
#  REVOKE MODE
# =====================================================================
if ($IsRevokeMode) {
    # An emergency path. The gates and the publish-time checks below are
    # deliberately skipped here: a revoke is needed exactly when the tree
    # is dirty because the vulnerability is still being fixed, and
    # demanding a clean git status and a green pytest first would block
    # the one action that has to be possible immediately.
    Write-Step "Otzyv versii: $Revoke"

    if (-not (Test-Path $LocalRel)) { Fail 'na servere net releases.json - otzyvat nechego' }

    $revokeArgs = @('revoke', $Revoke, '--reason', $Reason, '--releases', $LocalRel, '--out', $NewRel)
    $revokeResult = Invoke-ReleaseTool $revokeArgs
    Write-Ok ("otozvano: " + ($revokeResult.revoked -join ', '))
    Write-Ok "manifest budet ukazyvat na $($revokeResult.newest_live)"

    $minMode = if ($KeepMinSupported) { 'keep' } else { 'newest-live' }
    if ($KeepMinSupported) {
        Write-Plan 'min_supported_version ostavlen bez izmeneniy (-KeepMinSupported)'
    }
    else {
        Write-Plan "min_supported_version podnyat do $($revokeResult.newest_live)"
        Write-Plan '  (bez etogo otzyv - kosmetika: u lyudey eta versiya uzhe ustanovlena)'
    }

    $maniArgs = @('build-manifest', '--releases', $NewRel, '--out', $NewMani, '--min-mode', $minMode)
    if ($HasRemoteManifest) { $maniArgs += @('--current', $LocalMani) }
    $manifest = Invoke-ReleaseTool $maniArgs

    Invoke-ReleaseTool @('render-index', '--releases', $NewRel,
                         '--out-index', $NewIndex, '--out-readme', $NewReadme) | Out-Null

    Write-Step 'Itogovyy manifest'
    Get-Content $NewMani -Raw | Write-Host
    Write-Step 'Fayly k udaleniyu na servere'
    if ($revokeResult.delete_files) {
        $revokeResult.delete_files | ForEach-Object { Write-Plan $_ }
    }
    else { Write-Plan '(net)' }

    if ($DryRun) {
        Write-Host "`n-DryRun: server i git ne tronuty." -ForegroundColor Yellow
        exit 0
    }

    Write-Step 'Vykladka'
    Invoke-Checked 'scp' (@('-q') + $SshOpts + @($NewRel, "${SshTarget}:$RemoteRel")) 'scp releases.json'
    Invoke-Checked 'scp' (@('-q') + $SshOpts + @($NewIndex, "${SshTarget}:$RemoteDir/$($cfg.index_filename)")) 'scp index.html'
    Invoke-Checked 'scp' (@('-q') + $SshOpts + @($NewReadme, "${SshTarget}:$RemoteDir/$($cfg.readme_filename)")) 'scp README.txt'

    # Manifest last, via a temporary name: a client polling right now must
    # never read a half-written file.
    Invoke-Checked 'scp' (@('-q') + $SshOpts + @($NewMani, "${SshTarget}:$RemoteMani.tmp")) 'scp version.json'
    Invoke-Ssh "mv '$RemoteMani.tmp' '$RemoteMani'" 'mv version.json' | Out-Null
    Write-Ok "manifest obnovlen: $($manifest.version)"

    foreach ($file in $revokeResult.delete_files) {
        Invoke-Ssh "rm -f '$RemoteDir/$file'" "rm $file" | Out-Null
        Write-Ok "udalen $file"
    }

    Write-Host "`nOtzyv zavershen." -ForegroundColor Green
    exit 0
}

# =====================================================================
#  PUBLISH MODE
# =====================================================================

# ---- 1. version.py == pyproject.toml --------------------------------
Write-Step 'Proverka 1: versiya soglasovana'
$Version = (& uv run python -c "from app.version import __version__; print(__version__)")
if ($LASTEXITCODE -ne 0) { Fail 'ne udalos prochitat app/version.py' }
$Version = $Version.Trim()

$pyprojectVersion = ([regex]::Match((Get-Content 'pyproject.toml' -Raw),
                    '(?m)^version\s*=\s*"(\d+\.\d+\.\d+)"')).Groups[1].Value
if ($pyprojectVersion -ne $Version) {
    Fail "app/version.py ($Version) i pyproject.toml ($pyprojectVersion) razoshlis"
}
Write-Ok $Version

# ---- 2. Strictly newer than what is published -----------------------
Write-Step 'Proverka 2: versiya rastet'
$planArgs = @('plan', $Version)
if (Test-Path $LocalRel)  { $planArgs += @('--releases', $LocalRel) }
if ($HasRemoteManifest)   { $planArgs += @('--manifest', $LocalMani) }
$plan = Invoke-ReleaseTool $planArgs
Write-Ok "$($plan.current_version) -> $Version, min_supported_version = $($plan.min_supported_version)"

# ---- 3. Clean working tree ------------------------------------------
Write-Step 'Proverka 3: git chistyy'
$dirty = & git -C $RepoRoot status --porcelain
if ($dirty) {
    Write-Host $dirty -ForegroundColor Yellow
    Fail 'v dereve est nezakommichennye pravki - sobrannyy .exe im ne sootvetstvuet'
}
Write-Ok 'nezakommichennykh pravok net'

# ---- 4. CHANGELOG (checked inside update-releases, previewed here) ---
Write-Step 'Proverka 4: CHANGELOG.md'
Write-Ok 'proveryaetsya pri sborke releases.json (sm. shag nizhe)'

# ---- 5. Installer exists and is newer than the sources --------------
Write-Step 'Proverka 5: .exe svezhee ischodnikov'
$ExePath = Join-Path $ClientDir "dist\$($plan.installer_file)"
if (-not (Test-Path $ExePath)) { Fail "ne nayden $ExePath - zapusti .\build.ps1" }

# Only git-tracked files. Walking the directories instead would always
# report something newer than the .exe: the gates below run pytest, which
# writes __pycache__/*.pyc right inside client/app/, so this check would
# never pass and would teach everyone to ignore it.
$tracked = & git -C $RepoRoot ls-files 'client/app' 'shared'
if ($LASTEXITCODE -ne 0) { Fail 'git ls-files ne otrabotal' }

$newestSource = $null
foreach ($relative in $tracked) {
    $full = Join-Path $RepoRoot $relative
    if (-not (Test-Path $full)) { continue }
    $stamp = (Get-Item $full).LastWriteTimeUtc
    if ($null -eq $newestSource -or $stamp -gt $newestSource) {
        $newestSource = $stamp
        $newestSourceFile = $relative
    }
}
$exeStamp = (Get-Item $ExePath).LastWriteTimeUtc
if ($null -ne $newestSource -and $exeStamp -lt $newestSource) {
    Fail ("$($plan.installer_file) sobran ranshe, chem izmenen $newestSourceFile`n" +
          "  .exe: $exeStamp UTC, ischodnik: $newestSource UTC`n" +
          '  Peresoberi: .\build.ps1')
}
Write-Ok "$($plan.installer_file) svezhee vsekh otslezhivaemykh ischodnikov"

# ---- 6. (release key already checked above) --------------------------

# ---- 7. Digit guard --------------------------------------------------
Write-Step 'Proverka 7: strazh razryada'
$tags = & git -C $RepoRoot tag --list 'v*.*.*' --sort=-v:refname
if (-not $tags) {
    Write-Skip 'v repozitorii net relizynykh tegov - sravnivat ne s chem (pervyy zapusk)'
}
else {
    $lastTag = @($tags)[0]
    $lastVersion = $lastTag.TrimStart('v')
    $oldParts = $lastVersion.Split('.')
    $newParts = $Version.Split('.')
    $patchOnly = ($oldParts[0] -eq $newParts[0]) -and ($oldParts[1] -eq $newParts[1])

    if (-not $patchOnly) {
        Write-Ok "podnyat starshiy razryad ($lastVersion -> $Version), proverka ne nuzhna"
    }
    else {
        $changed = & git -C $RepoRoot diff --name-only "$lastTag..HEAD" -- $GuardedPaths
        if ($changed) {
            Write-Host ''
            Write-Host "VNIMANIE: s reliza $lastTag izmeneny:" -ForegroundColor Yellow
            $changed | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
            Write-Host "no versiya podnyata tolko v tretyem razryade ($lastVersion -> $Version)." -ForegroundColor Yellow
            Write-Host "Esli sovmestimost slomana, klienty $lastVersion molcha perestanut" -ForegroundColor Yellow
            Write-Host 'soedinyatsya i ne poymut pochemu.' -ForegroundColor Yellow
            if (-not $Force) { Fail 'povtori s -Force, esli uveren' }
            Write-Ok '-Force: prodolzhaem'
        }
        else {
            Write-Ok "protokolnye fayly s $lastTag ne menyalis"
        }
    }
}

# ---- 0. Gates (skipped on -DryRun) -----------------------------------
if ($DryRun) {
    Write-Step 'Geyty'
    Write-Skip '-DryRun: ruff/mypy/pytest ne zapuskayutsya (plan dolzhen byt dostupen vsegda)'
}
else {
    foreach ($module in @('shared', 'client')) {
        Write-Step "Geyty: $module"
        Push-Location (Join-Path $RepoRoot $module)
        try {
            Invoke-Checked 'uv' @('run', 'ruff', 'check', '.') "ruff check ne proshel v $module"
            Invoke-Checked 'uv' @('run', 'ruff', 'format', '--check', '.') "ruff format ne proshel v $module"
            if ($module -eq 'shared') {
                Invoke-Checked 'uv' @('run', 'mypy', 'protocol.py', 'update_manifest.py') 'mypy ne proshel v shared'
            }
            else {
                Invoke-Checked 'uv' @('run', 'mypy', 'app', 'release_tools.py', 'gen_release_key.py') 'mypy ne proshel v client'
                Invoke-Checked 'uv' @('run', 'pytest', '-q') 'pytest ne proshel v client'
            }
        }
        finally { Pop-Location }
        Write-Ok $module
    }
    Set-Location $ClientDir
}

# ---- 8. Free space on the VPS ---------------------------------------
Write-Step 'Proverka 8: mesto na servere'
$exeSize = (Get-Item $ExePath).Length
$availRaw = Invoke-Ssh "df -B1 --output=avail '$RemoteDir' | tail -1" 'df ne otrabotal'
$avail = [int64](($availRaw -join '').Trim())
$afterGb = [math]::Round(($avail - $exeSize) / 1GB, 2)
if ($afterGb -lt $MinFreeGb) {
    Fail "posle zalivki ostalos by $afterGb GB, trebuetsya ne menshe $MinFreeGb GB (-MinFreeGb)"
}
Write-Ok "svobodno $([math]::Round($avail / 1GB, 2)) GB, posle zalivki ostanetsya $afterGb GB"

# ---- Build releases.json / manifest / pages locally ------------------
Write-Step 'Sborka metadannykh'
$updateArgs = @('update-releases', $Version, '--exe', $ExePath,
                '--changelog', (Join-Path $RepoRoot 'CHANGELOG.md'), '--out', $NewRel)
if (Test-Path $LocalRel) { $updateArgs += @('--releases', $LocalRel) }
if ($DataFormatChange)   { $updateArgs += '--data-format-change' }
$update = Invoke-ReleaseTool $updateArgs
Write-Ok "sha256 = $($update.sha256), razmer = $($update.size) bayt"
if ($DataFormatChange) {
    Write-Plan 'versiya pomechena kak menyayushchaya format dannykh (predupreghdenie ob otkate)'
}

$maniArgs = @('build-manifest', '--releases', $NewRel, '--out', $NewMani,
              '--min-mode', 'publish', '--publish-version', $Version)
if ($HasRemoteManifest) { $maniArgs += @('--current', $LocalMani) }
$manifest = Invoke-ReleaseTool $maniArgs

Invoke-ReleaseTool @('render-index', '--releases', $NewRel,
                     '--out-index', $NewIndex, '--out-readme', $NewReadme) | Out-Null
Write-Ok 'index.html i README.txt sgenerirovany'

Write-Step 'Itogovyy manifest'
Get-Content $NewMani -Raw | Write-Host

Write-Step 'Fayly k udaleniyu (rotatsiya arkhiva)'
if ($update.delete_files) {
    $update.delete_files | ForEach-Object { Write-Plan $_ }
}
else { Write-Plan '(net)' }

Write-Step 'Tekst dlya bannera obnovleniya'
Write-Host $manifest.release_notes

if ($DryRun) {
    Write-Host "`n-DryRun: server i git ne tronuty." -ForegroundColor Yellow
    Write-Host "Bylo by zalito: $($plan.installer_file), releases.json, index.html, README.txt, version.json"
    Write-Host "Bylo by postavleno teg: v$Version"
    exit 0
}

# ---- Upload ----------------------------------------------------------
# Order matters. Clients poll version.json every 30 minutes and can land
# exactly in the middle of this, so the manifest goes last: at no point
# may it name a file the server doesn't have yet.
$RemoteExe = "$RemoteDir/$($plan.installer_file)"

Write-Step "Zalivka: $($plan.installer_file)"
Invoke-ScpInstallerWithRetry $ExePath "${SshTarget}:$RemoteExe.tmp"
Invoke-Ssh "mv '$RemoteExe.tmp' '$RemoteExe'" 'mv .exe' | Out-Null
Write-Ok 'zalit'

Write-Step 'Sverka sha256 na servere'
# Without this the manifest can end up describing one file while the
# server serves another (a truncated or retried upload), and the only way
# that surfaces is user complaints about a failed update.
$remoteSum = ((Invoke-Ssh "sha256sum '$RemoteExe'" 'sha256sum ne otrabotal') -join '').Trim().Split(' ')[0]
if ($remoteSum -ne $update.sha256) {
    Invoke-Ssh "rm -f '$RemoteExe'" 'rm bitogo .exe' | Out-Null
    Fail ("sha256 na servere ne sovpal s lokalnym:`n" +
          "  lokalno: $($update.sha256)`n" +
          "  server:  $remoteSum`n" +
          '  Zalityy fayl udalen, version.json ne tronut. Povtori vykladku.')
}
Write-Ok $remoteSum

Write-Step 'Zalivka metadannykh'
Invoke-Checked 'scp' (@('-q') + $SshOpts + @($NewRel, "${SshTarget}:$RemoteRel")) 'scp releases.json'
Invoke-Checked 'scp' (@('-q') + $SshOpts + @($NewIndex, "${SshTarget}:$RemoteDir/$($cfg.index_filename)")) 'scp index.html'
Invoke-Checked 'scp' (@('-q') + $SshOpts + @($NewReadme, "${SshTarget}:$RemoteDir/$($cfg.readme_filename)")) 'scp README.txt'
Write-Ok 'releases.json, index.html, README.txt'

Write-Step 'Zalivka manifesta (poslednim)'
Invoke-Checked 'scp' (@('-q') + $SshOpts + @($NewMani, "${SshTarget}:$RemoteMani.tmp")) 'scp version.json'
Invoke-Ssh "mv '$RemoteMani.tmp' '$RemoteMani'" 'mv version.json' | Out-Null
Write-Ok "opublikovana versiya $($manifest.version)"

Write-Step 'Rotatsiya arkhiva'
if ($update.delete_files) {
    foreach ($file in $update.delete_files) {
        Invoke-Ssh "rm -f '$RemoteDir/$file'" "rm $file" | Out-Null
        Write-Ok "udalen $file"
    }
}
else { Write-Ok 'udalyat nechego' }

# ---- git tag ---------------------------------------------------------
Write-Step 'Git-teg'
& git -C $RepoRoot tag "v$Version"
if ($LASTEXITCODE -ne 0) { Fail "ne udalos postavit teg v$Version" }
Write-Ok "v$Version"

if ($PushTag) {
    Invoke-Checked 'git' @('-C', $RepoRoot, 'push', '--tags') 'git push --tags ne udalsya'
    Write-Ok 'teg otpravlen'
}
else {
    Write-Plan "teg tolko lokalno; otpravit: git push --tags (ili -PushTag v sleduyushchiy raz)"
}

Write-Host "`nReliz $Version opublikovan: $($cfg.download_base_url)" -ForegroundColor Green
