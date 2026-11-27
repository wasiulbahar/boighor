; Boighor installer (Inno Setup 6). Built by build.ps1:  ISCC /DMyAppVersion=x.y.z boighor.iss
; Per-user install (no admin prompt). The library in %LOCALAPPDATA%\Boighor is never touched,
; so upgrading or uninstalling keeps every book, photo and setting.

#ifndef MyAppVersion
  #define MyAppVersion "0.0.0"
#endif

[Setup]
; AppId must never change: it is how Windows knows a new setup is an upgrade of the same app
AppId={{6B0E7C2A-3F1D-4B8E-9A55-2C7E1D4F9B31}
AppName=Boighor
AppVersion={#MyAppVersion}
AppVerName=Boighor {#MyAppVersion}
AppPublisher=Boighor
DefaultDirName={autopf}\Boighor
DefaultGroupName=Boighor
DisableProgramGroupPage=yes
DisableDirPage=auto
PrivilegesRequired=lowest
OutputDir=release
OutputBaseFilename=Boighor-Setup-{#MyAppVersion}
SetupIconFile=boighor.ico
UninstallDisplayIcon={app}\Boighor.exe
UninstallDisplayName=Boighor
WizardStyle=modern
Compression=lzma2
SolidCompression=yes
CloseApplications=no
VersionInfoVersion={#MyAppVersion}
VersionInfoDescription=Boighor book catalog

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"
Name: "startup"; Description: "Start Boighor when Windows starts (runs quietly in the tray)"; GroupDescription: "Shortcuts:"; Flags: unchecked

[Files]
Source: "dist\Boighor.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "guide\Boighor-Guide.html"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\Boighor"; Filename: "{app}\Boighor.exe"
Name: "{autoprograms}\Boighor Guide"; Filename: "{app}\Boighor-Guide.html"
Name: "{autodesktop}\Boighor"; Filename: "{app}\Boighor.exe"; Tasks: desktopicon
Name: "{userstartup}\Boighor"; Filename: "{app}\Boighor.exe"; Parameters: "--no-browser"; Tasks: startup

[Run]
Filename: "{app}\Boighor.exe"; Description: "Open Boighor now"; Flags: nowait postinstall skipifsilent

[Code]
// Close a running Boighor (politely first, then firmly) so its exe can be replaced or removed.
procedure StopBoighor();
var rc: Integer;
begin
  Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
       '-NoProfile -WindowStyle Hidden -Command "try { Invoke-RestMethod -Method Post http://127.0.0.1:5000/api/shutdown -TimeoutSec 3 | Out-Null; Start-Sleep 2 } catch {}"',
       '', SW_HIDE, ewWaitUntilTerminated, rc);
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM Boighor.exe', '', SW_HIDE, ewWaitUntilTerminated, rc);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopBoighor();
  Result := '';
end;

function InitializeUninstall(): Boolean;
begin
  StopBoighor();
  Result := True;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
    SuppressibleMsgBox('Boighor was removed. Your library (books, photos, settings) is kept in ' +
           ExpandConstant('{localappdata}') + '\Boighor and Pictures\Boighor, ' +
           'so reinstalling Boighor brings everything back. Delete those folders yourself if you want it gone.',
           mbInformation, MB_OK, IDOK);
end;
