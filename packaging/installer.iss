#ifndef MyAppVersion
  #define MyAppVersion "4.0.1"
#endif
#ifndef SourceDir
  #define SourceDir "..\dist\EdiTool"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist"
#endif
#ifndef IconFile
  #define IconFile "assets\app.ico"
#endif

[Setup]
AppId={{9A3E5D72-4F61-4C8B-B19E-3E7C2F5D8A01}
AppName=EdiTool
AppVersion={#MyAppVersion}
AppVerName=EdiTool {#MyAppVersion}
AppPublisher=EdiTool Open Source (yellowdking)
AppCopyright=Copyright (c) yellowdking. MIT License.
AppPublisherURL=https://github.com/yellowdking/editool
AppSupportURL=https://github.com/yellowdking/editool/issues
DefaultDirName={autopf}\EdiTool
DefaultGroupName=EdiTool
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=EdiTool-windows-x64-setup
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\EdiTool.exe
Compression=lzma2/fast
SolidCompression=yes
WizardStyle=modern
ShowLanguageDialog=auto
CloseApplications=yes
AppMutex=Local\EdiTool_SingleInstance_Mutex
ChangesEnvironment=yes
VersionInfoVersion={#MyAppVersion}.0
VersionInfoTextVersion={#MyAppVersion}.0
VersionInfoProductName=EdiTool
VersionInfoProductVersion={#MyAppVersion}.0
VersionInfoProductTextVersion={#MyAppVersion}
VersionInfoDescription=EdiTool Setup
VersionInfoCompany=EdiTool Open Source (yellowdking)
VersionInfoCopyright=Copyright (c) yellowdking. MIT License.
VersionInfoOriginalFileName=EdiTool-windows-x64-setup.exe

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
#ifdef HasZhCN
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
#endif

[CustomMessages]
english.OpenWithEdiTool=Open with EdiTool
english.TaskPdfContext=Add "Open with EdiTool" to PDF context menu
english.TaskAddToPath=Add EdiTool to user PATH
english.GroupSystem=System integration
#ifdef HasZhCN
chinesesimplified.OpenWithEdiTool=使用 EdiTool 打开
chinesesimplified.TaskPdfContext=添加「使用 EdiTool 打开」到 PDF 右键菜单
chinesesimplified.TaskAddToPath=将 EdiTool 添加到用户 PATH
chinesesimplified.GroupSystem=系统集成
#endif

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "pdfcontextmenu"; Description: "{cm:TaskPdfContext}"; GroupDescription: "{cm:GroupSystem}"
Name: "addtopath"; Description: "{cm:TaskAddToPath}"; GroupDescription: "{cm:GroupSystem}"; Flags: unchecked

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\EdiTool"; Filename: "{app}\EdiTool.exe"
Name: "{group}\{cm:UninstallProgram,EdiTool}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\EdiTool"; Filename: "{app}\EdiTool.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Classes\SystemFileAssociations\.pdf\shell\EdiTool"; ValueType: string; ValueName: ""; ValueData: "{cm:OpenWithEdiTool}"; Tasks: pdfcontextmenu; Flags: uninsdeletekey
Root: HKCU; Subkey: "Software\Classes\SystemFileAssociations\.pdf\shell\EdiTool"; ValueType: string; ValueName: "Icon"; ValueData: """{app}\EdiTool.exe"",0"; Tasks: pdfcontextmenu
Root: HKCU; Subkey: "Software\Classes\SystemFileAssociations\.pdf\shell\EdiTool\command"; ValueType: string; ValueName: ""; ValueData: """{app}\EdiTool.exe"" ""%1"""; Tasks: pdfcontextmenu

[Run]
Filename: "{app}\EdiTool.exe"; Description: "{cm:LaunchProgram,EdiTool}"; Flags: nowait postinstall skipifsilent

[Code]
const
  EnvKey = 'Environment';

procedure EnvAddPath(PathToAdd: string);
var
  Paths: string;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', Paths) then
    Paths := '';
  if Pos(';' + Uppercase(PathToAdd) + ';', ';' + Uppercase(Paths) + ';') > 0 then
    Exit;
  if (Paths <> '') and (Paths[Length(Paths)] <> ';') then
    Paths := Paths + ';';
  Paths := Paths + PathToAdd;
  RegWriteStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', Paths);
end;

procedure EnvRemovePath(PathToRemove: string);
var
  Paths: string;
  P: Integer;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', Paths) then
    Exit;
  P := Pos(';' + Uppercase(PathToRemove) + ';', ';' + Uppercase(Paths) + ';');
  if P = 0 then
    Exit;
  if P = 1 then
    Delete(Paths, 1, Length(PathToRemove) + 1)
  else
    Delete(Paths, P - 1, Length(PathToRemove) + 1);
  RegWriteStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', Paths);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if (CurStep = ssPostInstall) and WizardIsTaskSelected('addtopath') then
    EnvAddPath(ExpandConstant('{app}'));
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
    EnvRemovePath(ExpandConstant('{app}'));
end;
