; 同舟 SyncArk 的 Windows 安装包脚本（Inno Setup 6）
; 打包机上的产物是 dist\SyncArk\ 整个目录，这里把它装进 用户目录\Programs\SyncArk，
; 不需要管理员权限，卸载走系统「应用和功能」。

#ifndef AppVer
  #define AppVer "1.4.0-alpha10"
#endif

#define AppName "SyncArk"
#define AppCn "同舟 SyncArk"
#define Publisher "yangdejun029"

[Setup]
AppId={{6F1B2C74-8D3A-4E21-9E5B-3C7A1D2F4B88}
AppName={#AppCn}
AppVersion={#AppVer}
AppVerName={#AppCn} {#AppVer}
AppPublisher={#Publisher}
AppPublisherURL=https://github.com/yangdejun029/SyncArk
DefaultDirName={localappdata}\Programs\SyncArk
DefaultGroupName={#AppCn}
DisableProgramGroupPage=yes
OutputDir=out
OutputBaseFilename=SyncArk-Setup-x64
SetupIconFile=installer\syncark.ico
UninstallDisplayIcon={app}\SyncArk.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
CloseApplications=yes
RestartApplications=no
ShowLanguageDialog=no

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："; Flags: checkedonce
Name: "autostart"; Description: "开机自动启动（登录后直接进托盘）"; GroupDescription: "附加任务："; Flags: unchecked

[Files]
Source: "dist\SyncArk\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{group}\{#AppCn}"; Filename: "{app}\SyncArk.exe"
Name: "{group}\卸载 {#AppCn}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppCn}"; Filename: "{app}\SyncArk.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; \
    ValueName: "SyncArk"; ValueData: """{app}\SyncArk.exe"" --silent"; \
    Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\SyncArk.exe"; Description: "现在启动 {#AppCn}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{cmd}"; Parameters: "/c taskkill /f /im SyncArk.exe"; Flags: runhidden; RunOnceId: "KillApp"