; KDDesk installer (project plan, stage 8Г) - Inno Setup 6 script.
;
; Compile with (from client/):
;     ISCC installer.iss
; or just client\build.ps1, which finds ISCC.exe, sets KDDESK_VERSION and
; makes sure installer\redist\VC_redist.x64.exe exists first.

#define MyAppName "KDDesk"
#define MyAppPublisher "KDDesk"
#define MyAppExeName "KDDesk.exe"

; NEVER change this GUID once a build has been released - Windows uses it
; to decide "same app, newer version" (upgrade in place) vs. "a different
; app" (installs side by side, orphaning the old one). Generated once for
; this project with `uv run python -c "import uuid; print(uuid.uuid4())"`.
#define MyAppId "{{BB5B7404-8103-4E20-A020-FE729980B53D}"

; Version comes from the KDDESK_VERSION environment variable (set by
; build.ps1 from app/version.py's __version__), not Inno's own /D
; preprocessor flag - ISPP parses a /D value as a preprocessor *expression*,
; and a dotted version like 1.0.0 isn't a valid literal for one. Falls back
; to "1.0.0" so this file still compiles standalone (ISCC installer.iss,
; no build.ps1 involved).
#define MyAppVersion GetEnv("KDDESK_VERSION")
#if MyAppVersion == ""
  #define MyAppVersion "1.0.0"
#endif

; Clear compile-time error instead of a confusing "Source file not found"
; further down if no one has run build.ps1 (which downloads this) yet.
#if !FileExists("installer\redist\VC_redist.x64.exe")
  #error Нет installer\redist\VC_redist.x64.exe - запусти build.ps1 (скачает сам) или положи файл вручную
#endif

[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\KDDesk
DefaultGroupName=KDDesk
; Program Files + admin (project plan, stage 8Г decision) - consequence:
; every future update (stage 8Д, autoupdate) will show a UAC prompt, no
; silent background install. Accepted trade-off, not revisited here.
PrivilegesRequired=admin
; x64compatible, not x64: the latter is deprecated as of Inno Setup 6.3 and
; would needlessly refuse to install under ARM64 Windows's x64 emulation.
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=dist
OutputBaseFilename=KDDesk-Setup-{#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
DisableProgramGroupPage=yes
DisableDirPage=auto
; Installing over an existing copy re-uses its path without asking again.
UsePreviousAppDir=yes
; Lets the installer detect a running instance (app/single_instance.py's
; Global\KDDesk mutex) and offer to close it before overwriting its files -
; Windows Restart Manager (CloseApplications) does the actual work; the
; mutex is just how it recognizes this specific app's process.
AppMutex=Global\KDDesk
CloseApplications=yes
RestartApplications=no
UninstallDisplayName={#MyAppName}
#if FileExists("assets\kddesk.ico")
SetupIconFile=assets\kddesk.ico
UninstallDisplayIcon={app}\_internal\assets\kddesk.ico
#else
UninstallDisplayIcon={app}\{#MyAppExeName}
#endif

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"

[Tasks]
; checkedonce means an in-place update run (installer launched silently by
; app/updater.py, project plan stage 8Д.1) never re-forces this checkbox -
; deliberately not "fixed": the HKCU\...\Run entry an earlier install wrote
; is untouched by a silent Setup run (this task's [Run] line below is
; skipifsilent), the install folder doesn't move, and
; sync_autostart_command() (app/autostart.py, called on every frozen
; startup) repairs a stale command string on its own. Nothing here needs
; checkedonce's behavior changed for auto-update to work correctly.
Name: "autostart"; Description: "Запускать KDDesk при входе в Windows"; Flags: checkedonce
Name: "desktopicon"; Description: "Создать значок на рабочем столе"; Flags: unchecked

[Files]
; ignoreversion: installing over an existing copy must always replace every
; file - without it, Inno compares file versions and can leave stale DLLs
; behind if a newer build happens to carry an unversioned/older-stamped one.
Source: "dist\KDDesk\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
; Not installed alongside the app - extracted to a temp file and run once
; from [Code] below (see PrepareToInstall), only if not already present.
Source: "installer\redist\VC_redist.x64.exe"; DestDir: "{tmp}"; Flags: dontcopy

[Icons]
#if FileExists("assets\kddesk.ico")
Name: "{group}\KDDesk"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\_internal\assets\kddesk.ico"
Name: "{autodesktop}\KDDesk"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\_internal\assets\kddesk.ico"; Tasks: desktopicon
#else
Name: "{group}\KDDesk"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\KDDesk"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon
#endif

[Run]
; runasoriginaluser is required: this installer runs elevated (admin), and
; without it HKCU\...\Run would be written into the Administrator's own
; hive, not the actual logged-in user's - see app/autostart.py.
Filename: "{app}\{#MyAppExeName}"; Parameters: "--enable-autostart"; Flags: runasoriginaluser runhidden waituntilterminated; Tasks: autostart
Filename: "{app}\{#MyAppExeName}"; Description: "Запустить KDDesk"; Flags: nowait postinstall skipifsilent runasoriginaluser
; Project plan, stage 8Д.1: the line above is skipifsilent, so it never
; fires for a silent auto-update run (app/updater.py always passes
; /SILENT). This second line exists only for that case - gated by
; ShouldRestartAfterSilentUpdate below, which is true exactly when Setup
; was launched with /KDDESKRESTART=1 (app/updater.py's watcher script
; passes this explicitly; a normal interactive/manual run never does).
; --after-update (project plan, stage 8Е) tells app/gui/__main__.py to show
; the window instead of minimizing to tray, and to report the install
; result in the update banner - a silent restart that came back to the
; tray with no visible sign of anything left the person who clicked
; "Обновить" unable to tell whether it worked.
Filename: "{app}\{#MyAppExeName}"; Parameters: "--after-update"; Flags: nowait runasoriginaluser; Check: ShouldRestartAfterSilentUpdate

[UninstallRun]
; TODO(ux): runasoriginaluser в [UninstallRun] не поддерживается Inno Setup.
; Деинсталлятор работает от админа, поэтому --disable-autostart чистит
; HKCU того, кто удаляет. Если это тот же пользователь (обычный случай) —
; запись снимается корректно; если удаляет другой админ — запись остаётся
; висеть у исходного пользователя и указывать на удалённый .exe.
Filename: "{app}\{#MyAppExeName}"; Parameters: "--disable-autostart"; Flags: runhidden waituntilterminated; RunOnceId: "DisableAutostart"

; %LOCALAPPDATA%\KDDesk\ (device identity, Ed25519 keys, trusted-device
; history, logs) is deliberately NEVER removed - not here, and there is no
; [UninstallDelete] section in this file for it. That data must survive
; both reinstallation and uninstallation; deleting it would silently reset
; a user's device identity and trust relationships.

[Code]
// Project plan, stage 8Д.1: /KDDESKRESTART=1 is a custom command-line
// parameter (Inno's {param:...} syntax), passed only by
// app/updater.py's watcher script (spawn_update_watcher) when it launches
// Setup /SILENT after a user clicked "Обновить" - never present on a
// manual/interactive run, so this Check function is false there and the
// existing postinstall/skipifsilent [Run] line (unaffected by this change)
// handles that case as it always has.
function ShouldRestartAfterSilentUpdate: Boolean;
begin
  Result := ExpandConstant('{param:KDDESKRESTART|0}') = '1';
end;

function VCRedistNeedsInstall: Boolean;
var
  Installed: Cardinal;
begin
  // HKLM64, not HKLM: a 32-bit Inno Setup process (or ISCC) without an
  // explicit 64-bit view would read/write WOW6432Node instead and always
  // conclude the redist is missing, even when it's genuinely installed.
  Result := not (
    RegQueryDWordValue(HKLM64, 'SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\X64', 'Installed', Installed)
    and (Installed = 1)
  );
end;

procedure InstallVCRedist;
var
  ResultCode: Integer;
begin
  ExtractTemporaryFile('VC_redist.x64.exe');
  if not Exec(ExpandConstant('{tmp}\VC_redist.x64.exe'), '/install /quiet /norestart', '',
    SW_SHOW, ewWaitUntilTerminated, ResultCode) then
  begin
    MsgBox('Не удалось запустить установщик Visual C++ Redistributable. ' +
      'Установите его вручную: https://aka.ms/vs/17/release/vc_redist.x64.exe', mbError, MB_OK);
    Exit;
  end;
  // 0: success. 1638: a newer version is already installed. 3010: success,
  // reboot required. Anything else is a genuine failure.
  if (ResultCode <> 0) and (ResultCode <> 1638) and (ResultCode <> 3010) then
    MsgBox('Установка Visual C++ Redistributable завершилась с кодом ' + IntToStr(ResultCode) +
      '. KDDesk может не запуститься без него - установите вручную: ' +
      'https://aka.ms/vs/17/release/vc_redist.x64.exe', mbError, MB_OK);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if VCRedistNeedsInstall then
    InstallVCRedist;
end;
