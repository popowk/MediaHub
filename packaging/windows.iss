[Setup]
AppId=MediaHub.Local
AppName=MediaHub
AppVersion={#AppVersion}
DefaultDirName={localappdata}\MediaHub
DefaultGroupName=MediaHub
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
OutputDir=.
OutputBaseFilename=MediaHub-Windows-Setup
Compression=lzma2
SolidCompression=yes
Uninstallable=yes
[Files]
Source: "{#Payload}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
[Icons]
Name: "{group}\MediaHub"; Filename: "{cmd}"; Parameters: "/c ""{app}\setup.cmd"""; WorkingDir: "{app}"
Name: "{userdesktop}\MediaHub"; Filename: "{cmd}"; Parameters: "/c ""{app}\setup.cmd"""; WorkingDir: "{app}"
[Run]
Filename: "{cmd}"; Parameters: "/c ""{app}\setup.cmd"""; WorkingDir: "{app}"; Flags: postinstall nowait skipifsilent
[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if FileExists(ExpandConstant('{app}\bootstrap.py')) then
    Result := 'MediaHub already exists in this folder. Stop the service and use its update feature; installer will not overwrite your installation.';
end;
