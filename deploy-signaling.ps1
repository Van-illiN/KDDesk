# =====================================================================
#  KDDesk - deploy signaling server to VPS
# =====================================================================
#  Run from the LOCAL Windows machine, from the monorepo root.
#
#  Steps (if any step fails, the script stops - nothing reaches server):
#    1. Local gates: git state, ruff, mypy, pytest.
#    2. Replace code on server: signaling-server/app + shared/protocol.py.
#       Configs (/etc/kddesk/signaling.env), .venv, pyproject.toml,
#       uv.lock are NOT touched.
#    3. Restart systemd service kddesk-signaling.
#    4. Health-check: GET https://kddesk.su/health -> {"status":"ok"}.
#
#  Needs: ssh + scp in PATH (built into Windows 10/11).
#  Auth: passwordless SSH key (already configured).
#
#  NOTE: this file is intentionally ASCII-only in code/comments so it
#  runs regardless of PowerShell's console codepage on Windows.
# =====================================================================

# Make console output UTF-8 so Russian text in messages shows correctly.
$OutputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# ---- Server settings (EDIT IF NEEDED) -------------------------------
$SshTarget      = 'root@kddesk.su'        # user@host you SSH into
$RemoteRoot     = '/opt/kddesk'           # deploy root on server
$ServiceName    = 'kddesk-signaling'      # systemd service
$HealthUrl      = 'https://kddesk.su/health'
$HealthOk       = '"status":"ok"'         # substring expected in reply

# What we upload: code only. No .env, no .venv, no pyproject.toml.
$AppLocal       = 'signaling-server\app'
$AppRemote      = "$RemoteRoot/signaling-server/app"
$ProtocolLocal  = 'shared\protocol.py'
$ProtocolRemote = "$RemoteRoot/shared/protocol.py"

# ---- Output helpers -------------------------------------------------
function Write-Step ($msg) { Write-Host "`n=== $msg ===" -ForegroundColor Cyan }
function Write-Ok   ($msg) { Write-Host "  OK: $msg"      -ForegroundColor Green }
function Fail       ($msg) { Write-Host "`nERROR: $msg"  -ForegroundColor Red; exit 1 }

# Run an external command, fail if its exit code is not 0.
function Invoke-Checked ($file, $arguments, $what) {
    & $file @arguments
    if ($LASTEXITCODE -ne 0) { Fail "$what (exit code $LASTEXITCODE)" }
}

# ---- 0. Are we in the monorepo root? --------------------------------
Write-Step '0. Proverka: zapusk iz kornya monorepo'
if (-not (Test-Path $AppLocal) -or -not (Test-Path $ProtocolLocal)) {
    Fail "Ne vizhu '$AppLocal' i '$ProtocolLocal'. Zapusti iz kornya monorepo (gde lezhat signaling-server, client, shared)."
}
Write-Ok 'struktura monorepo na meste'

# ---- 1. Local gates -------------------------------------------------

Write-Step '1a. git: net nekommichennyh izmeneniy'
$dirty = & git status --porcelain
if ($LASTEXITCODE -ne 0) { Fail 'git nedostupen ili eto ne git-repozitoriy' }
if ($dirty) {
    Write-Host $dirty -ForegroundColor Yellow
    Fail 'Est nekommichennye izmeneniya. Sdelay git commit (ili git stash) pered deploem.'
}
Write-Ok 'rabochee derevo chistoe'

Push-Location 'signaling-server'
try {
    Write-Step '1b. ruff check'
    Invoke-Checked 'uv' @('run', 'ruff', 'check', '.') 'ruff check ne proshel'
    Write-Ok 'ruff check chisto'

    Write-Step '1c. ruff format --check'
    Invoke-Checked 'uv' @('run', 'ruff', 'format', '--check', '.') 'ruff format: est neotformatirovanniy kod'
    Write-Ok 'formatirovanie v poryadke'

    Write-Step '1d. mypy --strict'
    Invoke-Checked 'uv' @('run', 'mypy', '.') 'mypy nashel oshibki tipov'
    Write-Ok 'tipy v poryadke'

    Write-Step '1e. pytest'
    Invoke-Checked 'uv' @('run', 'pytest', '-q') 'testy ne proshli'
    Write-Ok 'testy zelenye'
}
finally {
    Pop-Location
}

# ---- 2. Upload code to server ---------------------------------------
# Like "rsync --delete" via ssh+scp: delete old app/ first (so files
# removed locally do not linger as "ghosts"), then upload fresh.
# protocol.py is an editable dependency - one file in shared/, replaced
# in place; no uv sync needed for it.

Write-Step "2a. Udalyayu staruyu app/ na servere ($AppRemote)"
# -o LogLevel=QUIET glushit 'Connection closed by remote host' - komanda
# vypolnyaetsya, sessiya prosto zakryvaetsya rezko; soobshchenie pugaet zrya.
Invoke-Checked 'ssh' @('-o', 'LogLevel=QUIET', $SshTarget, "rm -rf '$AppRemote'") 'ne udalos udalit staruyu app/'
Write-Ok 'staraya app/ udalena'

Write-Step "2b. Gotovlyu chistuyu kopiyu app/ (bez __pycache__)"
# scp ne umeet isklyuchat vlozhennye papki, poetomu delaem vremennuyu
# kopiyu bez __pycache__ i zalivaem imenno ee. Lokalnyy proekt ne tronut.
$TmpApp = Join-Path $env:TEMP 'kddesk-deploy-app'
if (Test-Path $TmpApp) { Remove-Item $TmpApp -Recurse -Force }
Copy-Item $AppLocal $TmpApp -Recurse
Get-ChildItem $TmpApp -Recurse -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force
Write-Ok 'chistaya kopiya gotova'

Write-Step "2b. Zalivayu svezhuyu app/ -> $AppRemote"
Invoke-Checked 'scp' @('-r', $TmpApp, "${SshTarget}:$AppRemote") 'scp app/ ne udalsya'
Remove-Item $TmpApp -Recurse -Force   # ubiraem vremennuyu kopiyu
Write-Ok 'app/ zalita (tolko .py, bez .pyc)'

Write-Step "2c. Zalivayu shared/protocol.py -> $ProtocolRemote"
Invoke-Checked 'scp' @($ProtocolLocal, "${SshTarget}:$ProtocolRemote") 'scp protocol.py ne udalsya'
Write-Ok 'protocol.py zalit'

# ---- 3. Restart service ---------------------------------------------
Write-Step "3. Restart sluzhby $ServiceName"
Invoke-Checked 'ssh' @($SshTarget, "systemctl restart $ServiceName") 'systemctl restart ne udalsya'
Write-Ok 'sluzhba perezapushchena'

Start-Sleep -Seconds 3

# ---- 4. Health-check (external, via prod https domain) --------------
Write-Step "4. Health-check: GET $HealthUrl"
try {
    $resp = Invoke-WebRequest -Uri $HealthUrl -UseBasicParsing -TimeoutSec 10
    $body = $resp.Content
}
catch {
    Fail "Server ne otvetil na $HealthUrl posle restarta. Smotri logi: ssh $SshTarget 'journalctl -u $ServiceName -n 50 --no-pager'"
}

if ($body -match [regex]::Escape($HealthOk)) {
    Write-Ok "server zhiv, otvet: $($body.Trim())"
    Write-Host "`nDeploy zavershen uspeshno." -ForegroundColor Green
}
else {
    Fail "Server otvetil, no telo ne to (net '$HealthOk'). Poluceno: $body"
}
