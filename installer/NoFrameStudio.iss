; NoFrame Studio — Inno Setup 6 Installer Script (per-user, zero admin required)
; Build via: installer\build_installer.ps1

#ifndef MyAppVersion
  #define MyAppVersion "0.2.0-beta.1"
#endif

#ifndef UvExePath
  #define UvExePath "stage\tools\uv.exe"
#endif

#ifndef LauncherExePath
  #define LauncherExePath "..\dist\NoFrameStudio.exe"
#endif

#define MyAppName "NoFrame Studio"
#define MyAppPublisher "NoFrame Studio"
#define MyAppURL "https://github.com/Worgzz333r/noframe-studio"

[Setup]
AppId={{8F3D9E4A-2B74-4C9E-A510-7D4C2F91B203}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
DefaultDirName={localappdata}\NoFrameStudio
AppendDefaultDirName=yes
DisableDirPage=no
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
SetupIconFile=..\noframe_studio.ico
UninstallDisplayIcon={app}\noframe_studio.ico
OutputDir=..\dist
OutputBaseFilename=NoFrameStudio-Setup-{#MyAppVersion}
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
; Per-user installer (PrivilegesRequired=lowest) spawns uv.exe, which creates
; managed Python minor-version NTFS junctions; Inno Setup 6.7+ enables Windows
; RedirectionGuard by default, causing WinError 448 (untrusted mount point) in uv.
#if VER >= 0x06070000
RedirectionGuard=no
#endif

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Dirs]
Name: "{app}\logs"

[Files]
Source: "..\app_comfy.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\fs_tray.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#LauncherExePath}"; DestDir: "{app}"; DestName: "NoFrameStudio.exe"; Flags: ignoreversion
Source: "..\start_studio.bat"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\noframe_studio.vbs"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\setup.bat"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\update.bat"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\startup.html"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\requirements.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\app_config.example.json"; DestDir: "{app}"; Flags: ignoreversion; AfterInstall: WriteAppConfig
Source: "..\noframe_studio.ico"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\INSTALL.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\CHANGELOG.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\fs\*"; DestDir: "{app}\fs"; Excludes: "__pycache__,*.pyc,routes_dev.py"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\frontend\*"; DestDir: "{app}\frontend"; Excludes: "dev_panel.js"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#UvExePath}"; DestDir: "{app}\tools"; DestName: "uv.exe"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}\{#MyAppName}"; Filename: "{app}\NoFrameStudio.exe"; WorkingDir: "{app}"; IconFilename: "{app}\NoFrameStudio.exe"
Name: "{autoprograms}\{#MyAppName}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\NoFrameStudio.exe"; WorkingDir: "{app}"; IconFilename: "{app}\NoFrameStudio.exe"; Tasks: desktopicon

[Run]
Filename: "{cmd}"; Parameters: "/C """"{app}\setup.bat"" {code:GetSetupParams} > ""{app}\logs\setup_log.txt"" 2>&1"""; WorkingDir: "{app}"; StatusMsg: "Setting up isolated Python 3.12 runtime and dependencies..."; Flags: runhidden waituntilterminated
Filename: "{app}\NoFrameStudio.exe"; WorkingDir: "{app}"; Description: "Launch {#MyAppName}"; Flags: postinstall nowait skipifsilent; Check: HasVenvReady

[UninstallDelete]
Type: filesandordirs; Name: "{app}\.venv"
Type: filesandordirs; Name: "{app}\tools"
Type: filesandordirs; Name: "{app}\logs"
Type: filesandordirs; Name: "{app}\__pycache__"
Type: filesandordirs; Name: "{app}\fs\__pycache__"
Type: filesandordirs; Name: "{app}\fs\api\__pycache__"
Type: filesandordirs; Name: "{app}\fs\core\__pycache__"
Type: dirifempty; Name: "{app}\fs\api"
Type: dirifempty; Name: "{app}\fs\core"
Type: dirifempty; Name: "{app}\fs\data"
Type: dirifempty; Name: "{app}\fs\prompts"
Type: dirifempty; Name: "{app}\fs"
Type: files; Name: "{app}\fs_jobs.json"
Type: files; Name: "{app}\fs_jobs.json.bak"
Type: files; Name: "{app}\fs_jobs.json.tmp"
Type: files; Name: "{app}\.fs_jobs.json.*.tmp"
Type: files; Name: "{app}\.app_config.json.*.tmp"
Type: files; Name: "{app}\.ui_settings_v2.json.*.tmp"
Type: files; Name: "{app}\fs_pending.json"
Type: files; Name: "{localappdata}\NoFrameStudio\tray_ipc.json"
Type: files; Name: "{localappdata}\NoFrameStudio\tray_ipc.json.tmp*"
Type: dirifempty; Name: "{autoprograms}\{#MyAppName}"

[Code]
var
  EnginesPage: TWizardPage;
  ComfyEdit, LlmEdit: TNewEdit;
  ComfyHintLbl, LlmHintLbl: TNewStaticText;
  CreatedFreshConfig: Boolean;

function GetFileAttributesW(const lpFileName: String): Cardinal;
  external 'GetFileAttributesW@kernel32.dll stdcall';

procedure SafeDelTree(const DirPath: String);
var
  Attrs: Cardinal;
begin
  if not DirExists(DirPath) then
    Exit;
  Attrs := GetFileAttributesW(DirPath);
  { FILE_ATTRIBUTE_REPARSE_POINT = $0400: remove only the junction/symlink, never recurse into target }
  if (Attrs <> $FFFFFFFF) and ((Attrs and $0400) <> 0) then
    RemoveDir(DirPath)
  else
    DelTree(DirPath, True, True, True);
end;

function JsonEscape(const S: String): String;
var
  I: Integer;
  Ch: Char;
begin
  Result := '';
  for I := 1 to Length(S) do
  begin
    Ch := S[I];
    if Ch = '\' then
      Result := Result + '\\'
    else if Ch = '"' then
      Result := Result + '\"'
    else if Ch = #9 then
      Result := Result + '\t'
    else if Ch = #10 then
      Result := Result + '\n'
    else if Ch = #13 then
      Result := Result + '\r'
    else if Ord(Ch) >= 32 then
      Result := Result + Ch;
  end;
end;

procedure UpdateEngineHints;
var
  BaseDir, ComfyVal, LlmVal: String;
begin
  BaseDir := AddBackslash(WizardDirValue);

  ComfyVal := Trim(ComfyEdit.Text);
  if ComfyVal = '' then
    ComfyHintLbl.Caption := 'Will use: ' + BaseDir + 'ComfyUI'
  else
    ComfyHintLbl.Caption := 'Will use: ' + ComfyVal;

  LlmVal := Trim(LlmEdit.Text);
  if LlmVal = '' then
    LlmHintLbl.Caption := 'Will use: ' + BaseDir + 'llm'
  else
    LlmHintLbl.Caption := 'Will use: ' + LlmVal;
end;

procedure OnEngineEditChange(Sender: TObject);
begin
  UpdateEngineHints;
end;

procedure OnBrowseComfyClick(Sender: TObject);
var
  Dir: String;
begin
  Dir := Trim(ComfyEdit.Text);
  if BrowseForFolder('Select existing ComfyUI folder', Dir, True) then
  begin
    ComfyEdit.Text := Dir;
    UpdateEngineHints;
  end;
end;

procedure OnBrowseLlmClick(Sender: TObject);
var
  Dir: String;
begin
  Dir := Trim(LlmEdit.Text);
  if BrowseForFolder('Select existing llama.cpp folder', Dir, True) then
  begin
    LlmEdit.Text := Dir;
    UpdateEngineHints;
  end;
end;

procedure InitializeWizard;
var
  DescLbl, ComfyLbl, LlmLbl: TNewStaticText;
  ComfyBtn, LlmBtn: TNewButton;
  BtnW, EditW, TopY: Integer;
begin
  EnginesPage := CreateCustomPage(
    wpSelectDir,
    'Existing AI Engines (Optional)',
    'Connect existing ComfyUI / llama.cpp folders if you already have them'
  );

  DescLbl := TNewStaticText.Create(EnginesPage);
  DescLbl.Parent := EnginesPage.Surface;
  DescLbl.Left := 0;
  DescLbl.Top := 0;
  DescLbl.Width := EnginesPage.SurfaceWidth;
  DescLbl.WordWrap := True;
  DescLbl.Caption := 'Leave blank to set up ComfyUI from Welcome after launch. You can add the optional AI Enhancer in Settings. Installing ComfyUI + Qwen 2.1 models locally requires ~25-30 GB of free disk space.';
  DescLbl.AutoSize := True;

  BtnW := ScaleX(82);
  EditW := EnginesPage.SurfaceWidth - BtnW - ScaleX(8);
  TopY := DescLbl.Top + DescLbl.Height + ScaleY(14);

  ComfyLbl := TNewStaticText.Create(EnginesPage);
  ComfyLbl.Parent := EnginesPage.Surface;
  ComfyLbl.Left := 0;
  ComfyLbl.Top := TopY;
  ComfyLbl.Width := EnginesPage.SurfaceWidth;
  ComfyLbl.Caption := 'ComfyUI folder (optional):';

  ComfyEdit := TNewEdit.Create(EnginesPage);
  ComfyEdit.Parent := EnginesPage.Surface;
  ComfyEdit.Left := 0;
  ComfyEdit.Top := ComfyLbl.Top + ComfyLbl.Height + ScaleY(4);
  ComfyEdit.Width := EditW;
  ComfyEdit.Text := '';
  ComfyEdit.OnChange := @OnEngineEditChange;

  ComfyBtn := TNewButton.Create(EnginesPage);
  ComfyBtn.Parent := EnginesPage.Surface;
  ComfyBtn.Left := EditW + ScaleX(8);
  ComfyBtn.Top := ComfyEdit.Top - ScaleY(1);
  ComfyBtn.Width := BtnW;
  ComfyBtn.Height := ScaleY(23);
  ComfyBtn.Caption := 'Browse...';
  ComfyBtn.OnClick := @OnBrowseComfyClick;

  ComfyHintLbl := TNewStaticText.Create(EnginesPage);
  ComfyHintLbl.Parent := EnginesPage.Surface;
  ComfyHintLbl.Left := 0;
  ComfyHintLbl.Top := ComfyEdit.Top + ComfyEdit.Height + ScaleY(4);
  ComfyHintLbl.Width := EnginesPage.SurfaceWidth;
  ComfyHintLbl.Font.Color := clGrayText;
  ComfyHintLbl.Caption := '';

  LlmLbl := TNewStaticText.Create(EnginesPage);
  LlmLbl.Parent := EnginesPage.Surface;
  LlmLbl.Left := 0;
  LlmLbl.Top := ComfyHintLbl.Top + ComfyHintLbl.Height + ScaleY(14);
  LlmLbl.Width := EnginesPage.SurfaceWidth;
  LlmLbl.Caption := 'LLM Sidecar (llama.cpp) folder (optional):';

  LlmEdit := TNewEdit.Create(EnginesPage);
  LlmEdit.Parent := EnginesPage.Surface;
  LlmEdit.Left := 0;
  LlmEdit.Top := LlmLbl.Top + LlmLbl.Height + ScaleY(4);
  LlmEdit.Width := EditW;
  LlmEdit.Text := '';
  LlmEdit.OnChange := @OnEngineEditChange;

  LlmBtn := TNewButton.Create(EnginesPage);
  LlmBtn.Parent := EnginesPage.Surface;
  LlmBtn.Left := EditW + ScaleX(8);
  LlmBtn.Top := LlmEdit.Top - ScaleY(1);
  LlmBtn.Width := BtnW;
  LlmBtn.Height := ScaleY(23);
  LlmBtn.Caption := 'Browse...';
  LlmBtn.OnClick := @OnBrowseLlmClick;

  LlmHintLbl := TNewStaticText.Create(EnginesPage);
  LlmHintLbl.Parent := EnginesPage.Surface;
  LlmHintLbl.Left := 0;
  LlmHintLbl.Top := LlmEdit.Top + LlmEdit.Height + ScaleY(4);
  LlmHintLbl.Width := EnginesPage.SurfaceWidth;
  LlmHintLbl.Font.Color := clGrayText;
  LlmHintLbl.Caption := '';
end;

function HasVenvReady: Boolean;
begin
  Result := FileExists(ExpandConstant('{app}\.venv\Scripts\pythonw.exe')) and
            FileExists(ExpandConstant('{app}\.venv\.setup_ok'));
end;

function GetCustomSetupExitCode: Integer;
begin
  if not HasVenvReady then
    Result := 1
  else
    Result := 0;
end;

function GetInstalledVersion(): String;
var
  Ver: String;
begin
  Result := '';
  if RegQueryStringValue(
    HKCU,
    'Software\Microsoft\Windows\CurrentVersion\Uninstall\{8F3D9E4A-2B74-4C9E-A510-7D4C2F91B203}_is1',
    'DisplayVersion',
    Ver
  ) then
    Result := Trim(Ver);
end;

function IsUpdatingExistingDir(): Boolean;
begin
  Result := FileExists(AddBackslash(WizardDirValue) + 'app_config.json');
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := False;
  if (PageID = EnginesPage.ID) and IsUpdatingExistingDir() then
    Result := True;
end;

function UpdateReadyMemo(
  Space, NewLine, MemoUserInfoInfo, MemoDirInfo, MemoTypeInfo,
  MemoComponentsInfo, MemoGroupInfo, MemoTasksInfo: String
): String;
var
  S, OldVer: String;
begin
  S := '';
  if IsUpdatingExistingDir() then
  begin
    OldVer := GetInstalledVersion();
    S := S + 'Update Mode:' + NewLine;
    if OldVer <> '' then
      S := S + Space + 'Updating existing installation (v' + OldVer + ' -> v{#MyAppVersion})' + NewLine
    else
      S := S + Space + 'Updating existing installation to v{#MyAppVersion}' + NewLine;
    S := S + Space + 'Your settings, models, pills, sliders, and history will be preserved.' + NewLine + NewLine;
  end;
  if MemoUserInfoInfo <> '' then
    S := S + MemoUserInfoInfo + NewLine + NewLine;
  if MemoDirInfo <> '' then
    S := S + MemoDirInfo + NewLine + NewLine;
  if MemoTypeInfo <> '' then
    S := S + MemoTypeInfo + NewLine + NewLine;
  if MemoComponentsInfo <> '' then
    S := S + MemoComponentsInfo + NewLine + NewLine;
  if MemoGroupInfo <> '' then
    S := S + MemoGroupInfo + NewLine + NewLine;
  if MemoTasksInfo <> '' then
    S := S + MemoTasksInfo;
  Result := S;
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if CurPageID = EnginesPage.ID then
    UpdateEngineHints;
  if CurPageID = wpFinished then
  begin
    if (not HasVenvReady) and (not WizardSilent) then
    begin
      MsgBox(
        'Python runtime setup did not complete (internet connection or antivirus may have blocked uv/PyPI).' + #13#10 + #13#10 +
        'Check the setup log for details:' + #13#10 +
        ExpandConstant('{app}\logs\setup_log.txt') + #13#10 + #13#10 +
        'You can retry anytime by running setup.bat inside the installation folder.',
        mbError,
        MB_OK
      );
    end;
  end;
end;

function InitializeSetup(): Boolean;
begin
  CreatedFreshConfig := False;
  Result := True;
  while CheckForMutexes('NoFrameStudioTrayMutex') or CheckForMutexes('FilthyStudiosTrayMutex') do
  begin
    if WizardSilent then
    begin
      Result := False;
      Exit;
    end;
    if MsgBox(
      'NoFrame Studio is currently running in the background.' + #13#10 + #13#10 +
      'Please right-click the NoFrame Studio tray icon and select Quit, then click Retry.',
      mbError,
      MB_RETRYCANCEL
    ) = IDCANCEL then
    begin
      Result := False;
      Exit;
    end;
  end;
end;

function GetSetupParams(Param: String): String;
begin
  if CreatedFreshConfig then
    Result := '--no-pause --auto-vram'
  else
    Result := '--no-pause';
end;

procedure WriteAppConfig;
var
  CfgPath, ComfyDir, LlmDir, OutDir, JsonText: String;
begin
  CfgPath := ExpandConstant('{app}\app_config.json');
  if not FileExists(CfgPath) then
  begin
    CreatedFreshConfig := True;
    ComfyDir := Trim(ComfyEdit.Text);
    if ComfyDir = '' then
      ComfyDir := ExpandConstant('{app}\ComfyUI');

    LlmDir := Trim(LlmEdit.Text);
    if LlmDir = '' then
      LlmDir := ExpandConstant('{app}\llm');

    OutDir := ExpandConstant('{app}\history');

    JsonText :=
      '{' + #10 +
      '  "comfy_dir": "' + JsonEscape(ComfyDir) + '",' + #10 +
      '  "comfy_python": "",' + #10 +
      '  "comfy_url": "http://127.0.0.1:8188",' + #10 +
      '  "comfy_unet": "qwen-image-2.1-UC-int8_convrot.safetensors",' + #10 +
      '  "comfy_clip": "qwen3vl_8b_w4a8.safetensors",' + #10 +
      '  "comfy_vae": "qwen_image_2.1_vae_bf16.safetensors",' + #10 +
      '  "comfy_upscaler": "4x-UltraSharp.pth",' + #10 +
      '  "llm_dir": "' + JsonEscape(LlmDir) + '",' + #10 +
      '  "llm_url": "http://127.0.0.1:8081",' + #10 +
      '  "llm_model": "Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf",' + #10 +
      '  "llm_mmproj": "mmproj-F16.gguf",' + #10 +
      '  "vram_profile": "8gb",' + #10 +
      '  "comfy_extra_args": "",' + #10 +
      '  "output_dir": "' + JsonEscape(OutDir) + '",' + #10 +
      '  "auto_start_comfy": true,' + #10 +
      '  "auto_start_llm": true,' + #10 +
      '  "history_limit": 0,' + #10 +
      '  "save_format": "png",' + #10 +
      '  "sam_variant": "auto",' + #10 +
      '  "sam_auto_unload": true,' + #10 +
      '  "download_speed_limit_mbps": 0' + #10 +
      '}' + #10;

    SaveStringToFile(CfgPath, UTF8Encode(JsonText), False);
  end;
end;

function InitializeUninstall(): Boolean;
begin
  Result := True;
  while CheckForMutexes('NoFrameStudioTrayMutex') or CheckForMutexes('FilthyStudiosTrayMutex') do
  begin
    if UninstallSilent then
    begin
      Result := False;
      Exit;
    end;
    if MsgBox(
      'NoFrame Studio is currently running in the background.' + #13#10 + #13#10 +
      'Please right-click the NoFrame Studio tray icon and select Quit, then click Retry.',
      mbError,
      MB_RETRYCANCEL
    ) = IDCANCEL then
    begin
      Result := False;
      Exit;
    end;
  end;
end;

function HasAnyConfigFile(const AppDir: String): Boolean;
begin
  Result :=
    FileExists(AppDir + '\app_config.json') or
    FileExists(AppDir + '\ui_settings_v2.json') or
    FileExists(AppDir + '\ui_settings.json') or
    FileExists(AppDir + '\pills.json') or
    FileExists(AppDir + '\sliders.json') or
    FileExists(AppDir + '\user_models.json');
end;

procedure DeleteConfigFiles(const AppDir: String);
begin
  DeleteFile(AppDir + '\app_config.json');
  DeleteFile(AppDir + '\app_config.json.tmp');
  DeleteFile(AppDir + '\app_config.json.bak');
  DeleteFile(AppDir + '\ui_settings_v2.json');
  DeleteFile(AppDir + '\ui_settings_v2.json.tmp');
  DeleteFile(AppDir + '\ui_settings_v2.json.bak');
  DeleteFile(AppDir + '\ui_settings.json');
  DeleteFile(AppDir + '\ui_settings.json.tmp');
  DeleteFile(AppDir + '\pills.json');
  DeleteFile(AppDir + '\pills.json.tmp');
  DeleteFile(AppDir + '\pills.json.bak');
  DeleteFile(AppDir + '\sliders.json');
  DeleteFile(AppDir + '\sliders.json.tmp');
  DeleteFile(AppDir + '\sliders.json.bak');
  DeleteFile(AppDir + '\user_models.json');
  DeleteFile(AppDir + '\user_models.json.tmp');
  DeleteFile(AppDir + '\user_models.json.bak');
  DeleteFile(AppDir + '\fs_jobs.json.bak');
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  AppDir: String;
  HasCfg, HasEngines, HasHistory: Boolean;
  Form: TSetupForm;
  InfoLbl: TNewStaticText;
  ChkCfg, ChkEngines, ChkHistory: TNewCheckBox;
  BtnOk, BtnCancel: TNewButton;
begin
  if (CurUninstallStep = usPostUninstall) and (not UninstallSilent) then
  begin
    AppDir := ExpandConstant('{app}');
    if not DirExists(AppDir) then
      Exit;

    HasCfg := HasAnyConfigFile(AppDir);
    HasEngines :=
      DirExists(AppDir + '\ComfyUI') or
      DirExists(AppDir + '\llm') or
      DirExists(AppDir + '\models');
    HasHistory := DirExists(AppDir + '\history');

    if (not HasCfg) and (not HasEngines) and (not HasHistory) then
    begin
      RemoveDir(AppDir + '\fs\api');
      RemoveDir(AppDir + '\fs\core');
      RemoveDir(AppDir + '\fs\data');
      RemoveDir(AppDir + '\fs\prompts');
      RemoveDir(AppDir + '\fs');
      RemoveDir(AppDir);
      Exit;
    end;

    Form := CreateCustomForm(ScaleX(430), ScaleY(220), False, True);
    try
      Form.Caption := 'Remove NoFrame Studio Data';
      Form.BorderStyle := bsDialog;
      Form.Position := poScreenCenter;

      InfoLbl := TNewStaticText.Create(Form);
      InfoLbl.Parent := Form;
      InfoLbl.Left := ScaleX(16);
      InfoLbl.Top := ScaleY(14);
      InfoLbl.Width := Form.ClientWidth - ScaleX(32);
      InfoLbl.WordWrap := True;
      InfoLbl.AutoSize := True;
      InfoLbl.Caption := 'Select any optional data inside the installation folder to delete (external ComfyUI/LLM folders are never touched):';

      ChkCfg := TNewCheckBox.Create(Form);
      ChkCfg.Parent := Form;
      ChkCfg.Left := ScaleX(16);
      ChkCfg.Top := InfoLbl.Top + InfoLbl.Height + ScaleY(14);
      ChkCfg.Width := Form.ClientWidth - ScaleX(32);
      ChkCfg.Caption := 'Remove settings, pills && sliders (app_config.json, pills.json, sliders.json)';
      ChkCfg.Enabled := HasCfg;
      ChkCfg.Checked := False;

      ChkEngines := TNewCheckBox.Create(Form);
      ChkEngines.Parent := Form;
      ChkEngines.Left := ScaleX(16);
      ChkEngines.Top := ChkCfg.Top + ChkCfg.Height + ScaleY(8);
      ChkEngines.Width := Form.ClientWidth - ScaleX(32);
      ChkEngines.Caption := 'Remove local AI engines && models in this folder (ComfyUI, llm, SAM 2.1)';
      ChkEngines.Enabled := HasEngines;
      ChkEngines.Checked := False;

      ChkHistory := TNewCheckBox.Create(Form);
      ChkHistory.Parent := Form;
      ChkHistory.Left := ScaleX(16);
      ChkHistory.Top := ChkEngines.Top + ChkEngines.Height + ScaleY(8);
      ChkHistory.Width := Form.ClientWidth - ScaleX(32);
      ChkHistory.Caption := 'Remove generated images && history (history\)';
      ChkHistory.Enabled := HasHistory;
      ChkHistory.Checked := False;

      BtnOk := TNewButton.Create(Form);
      BtnOk.Parent := Form;
      BtnOk.Width := ScaleX(120);
      BtnOk.Height := ScaleY(26);
      BtnOk.Left := Form.ClientWidth - BtnOk.Width - ScaleX(126);
      BtnOk.Top := Form.ClientHeight - BtnOk.Height - ScaleY(14);
      BtnOk.Caption := 'Remove Selected';
      BtnOk.ModalResult := mrOk;

      BtnCancel := TNewButton.Create(Form);
      BtnCancel.Parent := Form;
      BtnCancel.Width := ScaleX(102);
      BtnCancel.Height := ScaleY(26);
      BtnCancel.Left := Form.ClientWidth - BtnCancel.Width - ScaleX(16);
      BtnCancel.Top := BtnOk.Top;
      BtnCancel.Caption := 'Keep All Data';
      BtnCancel.ModalResult := mrCancel;
      BtnCancel.Default := True;
      BtnCancel.Cancel := True;

      if Form.ShowModal() = mrOk then
      begin
        if ChkCfg.Checked then
          DeleteConfigFiles(AppDir);
        if ChkEngines.Checked then
        begin
          SafeDelTree(AppDir + '\ComfyUI');
          SafeDelTree(AppDir + '\llm');
          SafeDelTree(AppDir + '\models');
        end;
        if ChkHistory.Checked then
          SafeDelTree(AppDir + '\history');
        RemoveDir(AppDir + '\fs\api');
        RemoveDir(AppDir + '\fs\core');
        RemoveDir(AppDir + '\fs\data');
        RemoveDir(AppDir + '\fs\prompts');
        RemoveDir(AppDir + '\fs');
        RemoveDir(AppDir);
      end;
    finally
      Form.Free;
    end;
  end;
end;
