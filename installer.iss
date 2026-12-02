; Cube Setlist Manager 安装包（Inno Setup 6）
; 由 build.bat 调用：ISCC /DAppVer=X installer.iss。
; 首装不预置 config.json（缺失时程序按默认值起），已装过的保留用户配置。
; 按用户安装（免管理员）：config.json/playlist.json 写 exe 同目录，
; 装到 Program Files 会因权限写不进去，故必须 {localappdata}。

#define AppName "Cube Setlist Manager"
#define AppDirName "CubeSetlistManager"
#define AppId "C8F2EC15-371F-4C34-B8DB-9824E24E602A"
#define PkgBase "CubeSetlistManager-Setup"
#define SrcDir "Cube Setlist Manager"
; PyInstaller 产物目录/exe 名=AppName；AppId 沿用旧 Cubase 版=已装用户
; 原地升级，目录名变化仅影响新装默认路径。
#ifndef AppVer
#define AppVer "0.0.0"
#endif

[Setup]
AppId={#AppId}
AppName={#AppName}
AppVersion={#AppVer}
AppVerName={#AppName} {#AppVer}
DefaultDirName={localappdata}\Programs\{#AppDirName}
PrivilegesRequired=lowest
DisableProgramGroupPage=yes
OutputDir=dist
OutputBaseFilename={#PkgBase}-{#AppVer}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
UninstallDisplayIcon={app}\{#AppName}.exe

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式(&D)"; \
    GroupDescription: "附加图标："

[Files]
; 运行时真实数据（config.json/playlist.json/crash.log）不入包——
; 覆盖安装时 exe 同目录已有的用户数据原样保留
Source: "dist\{#SrcDir}\{#SrcDir}.exe"; \
    DestDir: "{app}"; DestName: "{#AppName}.exe"; \
    Flags: ignoreversion
Source: "dist\{#SrcDir}\_internal\*"; \
    DestDir: "{app}\_internal"; \
    Flags: ignoreversion recursesubdirs createallsubdirs
Source: "dist\{#SrcDir}\version.txt"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist
; 随包乐器插件（与用户导入同构：exe 同级 plugins/，可删可换）
Source: "dist\{#SrcDir}\plugins\*"; DestDir: "{app}\plugins"; \
    Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist
Source: "config.example.json"; DestDir: "{app}"; Flags: ignoreversion
Source: "README.md"; DestDir: "{app}"; Flags: ignoreversion
; Cubase 直控 driver 预铺：Cubase 启动时扫描用户脚本目录自动加载（卸载不
; 回收——无主文件无害）；应用内「Cubase 直控部署」卡可重铺/立口/查状态
Source: "mr_driver\Local\CubeSetlistManager\CubeSetlistRemote\*.js"; \
    DestDir: "{userdocs}\Steinberg\Cubase\MIDI Remote\Driver Scripts\Local\CubeSetlistManager\CubeSetlistRemote"; \
    Flags: ignoreversion
; S1 控制器脚本预铺：bundle 三件平铺进用户设备目录即被 S1 加载（真机校准
; 2026-11-16：自动注册+按端口名自动绑口零手工；版本目录写死 Studio One 7，
; 升级大版本后由应用内部署卡按实况重铺——应用侧扫描最高版本目录）
Source: "s1_driver\CubeSetlistManager\CubeSetlistRemote\*"; \
    DestDir: "{userappdata}\PreSonus\Studio One 7\User Devices"; \
    Flags: ignoreversion
; 翻谱 APP 的 APK：build.bat 已从 mobile/ 拷入，缺失时跳过该行由 Inno 自动处理
Source: "dist\{#SrcDir}\CubeRemote.apk"; DestDir: "{app}"; \
    Flags: ignoreversion skipifsourcedoesntexist

[InstallDelete]
; 合一版原地升级清理：AppId 沿用旧 Cubase 版保原地升级，旧 exe 名与
; 新名不同会残留成双图标/双入口——装新文件前删旧名
Type: files; Name: "{app}\Cube Setlist Manager Cubase.exe"

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppName}.exe"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppName}.exe"; \
    Tasks: desktopicon

[Run]
Filename: "{app}\{#AppName}.exe"; Description: "立即运行 {#AppName}"; \
    Flags: nowait postinstall skipifsilent

[Code]
// 旧布局迁移：0.11.0-prerelease.2 及之前装在 {app} 下的中性子目录
// "Cube Setlist Manager" 里（config.json/playlist.json/crash.log）。本轮起
// exe 直装 {app} 根——装文件前把旧子目录的用户数据搬上来（搬完预置
// config 的 onlyifdoesntexist 才不会盖住真实数据），装完再清掉旧子目录。
procedure CurStepChanged(CurStep: TSetupStep);
var
    oldDir: string;
begin
    if CurStep = ssInstall then begin
        oldDir := ExpandConstant('{app}\Cube Setlist Manager');
        if DirExists(oldDir) and
           (not FileExists(ExpandConstant('{app}\config.json'))) then begin
            if FileCopy(oldDir + '\config.json',
                        ExpandConstant('{app}\config.json'), False) then
                DeleteFile(oldDir + '\config.json');
            if FileCopy(oldDir + '\playlist.json',
                        ExpandConstant('{app}\playlist.json'), False) then
                DeleteFile(oldDir + '\playlist.json');
            if FileCopy(oldDir + '\crash.log',
                        ExpandConstant('{app}\crash.log'), False) then
                DeleteFile(oldDir + '\crash.log');
        end;
    end;
    if CurStep = ssPostInstall then begin
        oldDir := ExpandConstant('{app}\Cube Setlist Manager');
        { 旧子目录还在且确实是旧布局（有我们的任一旧 exe 名）才整树清除 }
        if DirExists(oldDir) and
           (FileExists(oldDir + '\Cube Setlist Manager.exe') or
            FileExists(oldDir + '\Cube Setlist Manager Cubase.exe') or
            FileExists(oldDir + '\Cube Setlist Manager Studio One.exe') or
            FileExists(oldDir + '\Cube Setlist Manager S1.exe')) then
            DelTree(oldDir, True, True, True);
    end;
end;
