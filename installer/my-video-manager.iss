; scripts/build.ps1이 pyproject.toml의 버전, 앱 표시 이름(#306)과 절대 경로를 전달한다.
#ifndef AppVersion
  #error AppVersion is required. Run scripts/build.ps1.
#endif
#ifndef AppDirectory
  #error AppDirectory is required. Run scripts/build.ps1.
#endif
#ifndef InstallerOutput
  #error InstallerOutput is required. Run scripts/build.ps1.
#endif
; 표시 이름은 앱의 단일 원본(app_version.DISPLAY_NAME)에서 build.ps1이 만든 UTF-8(BOM) include가 정한다.
; 한글을 /D 명령줄 인자로 넘겨 코드 페이지에서 깨지지 않게 한다.
#ifndef DisplayNameInclude
  #error DisplayNameInclude is required. Run scripts/build.ps1.
#endif
#include DisplayNameInclude
#ifndef AppDisplayName
  #error AppDisplayName is required in DisplayNameInclude. Run scripts/build.ps1.
#endif

; 바로 가기 폴더: 제품 빌드는 사용자 시작 메뉴·바탕 화면, 격리 설치 테스트는 임시 폴더(ShortcutRoot)를 쓴다.
#ifdef IsolatedTest
  #ifndef ShortcutRoot
    #error ShortcutRoot is required for isolated tests.
  #endif
  #define ShortcutPrograms ShortcutRoot + "\Programs"
  #define ShortcutDesktop ShortcutRoot + "\Desktop"
#else
  #define ShortcutPrograms "{userprograms}"
  #define ShortcutDesktop "{userdesktop}"
#endif

#if defined(MaintenanceTestAppId) || defined(MaintenanceTestProfile)
  #ifndef IsolatedTest
    #error MaintenanceTestAppId and MaintenanceTestProfile require IsolatedTest.
  #endif
  #ifndef MaintenanceTestAppId
    #error MaintenanceTestAppId is required with MaintenanceTestProfile.
  #endif
  #ifndef MaintenanceTestProfile
    #error MaintenanceTestProfile is required with MaintenanceTestAppId.
  #endif
  #if MaintenanceTestProfile == ""
    #error MaintenanceTestProfile is required with MaintenanceTestAppId.
  #endif
  #if Pos("VideoCabinet-MaintenanceTest-", MaintenanceTestAppId) != 1
    #error MaintenanceTestAppId must start with VideoCabinet-MaintenanceTest- (never the product AppId).
  #endif
#endif

#if defined(IsolatedTest) && !defined(MaintenanceTestAppId)
  #define NoInstallRecord
#endif

[Setup]
#ifdef MaintenanceTestAppId
AppId={#MaintenanceTestAppId}
#else
AppId={{C50CA559-BED4-4FA2-AD83-C399DAEF2FBD}
#endif
AppName={#AppDisplayName}
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}
#ifdef MaintenanceTestProfile
DefaultDirName={#MaintenanceTestProfile}\Programs\MyVideoManager
#else
DefaultDirName={localappdata}\Programs\MyVideoManager
#endif
DefaultGroupName={#AppDisplayName}
DisableProgramGroupPage=yes
; 바로 가기 작업은 이전 선택을 기억하지 않는다. 바탕 화면 바로 가기는 [Code]가 설치 전 존재를 보고 다시 만들고,
; 지운 바로 가기를 설치가 되살리지 않는다(격리 설치 테스트가 이 PC의 실제 설치 기록과 섞이지 않는 효과도 있다).
UsePreviousTasks=no
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
#ifdef IsolatedTest
UsePreviousAppDir=no
#endif
#ifdef NoInstallRecord
Uninstallable=no
CreateUninstallRegKey=no
#else
Uninstallable=yes
#endif
; "설치된 앱" 목록 이름도 표시 이름을 따른다.
UninstallDisplayName={#AppDisplayName}
; 설치 폴더의 다중 크기 ICO를 가리켜 패치 설치로 아이콘 파일만 바뀌어도 설치된 앱 목록 아이콘이 따라 바뀐다.
UninstallDisplayIcon={app}\my_video_manager\app.ico
SetupIconFile={#AppDirectory}\my_video_manager\app.ico
OutputDir={#InstallerOutput}
#ifdef PatchInclude
OutputBaseFilename=VideoCabinet-Patch-{#AppVersion}
#else
OutputBaseFilename=VideoCabinet-Setup-{#AppVersion}
#endif
CloseApplications=yes
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"

[Tasks]
Name: "desktopicon"; Description: "바탕 화면에 바로 가기 만들기"; Flags: unchecked

[Files]
#ifdef PatchInclude
#include PatchInclude
#else
Source: "{#AppDirectory}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
#endif

[InstallDelete]
; 덮어 설치와 패치 설치 모두 옛 이름의 바로 가기를 지운다. 새 이름 바로 가기는 [Icons]가 만든다.
; 옛 이름: My Video Manager(v0.8.0까지 발행), 상영실(#301, 발행 전 개발판에서만 썼다).
; 한글 경로가 있어 이 파일은 UTF-8(BOM)으로 저장한다.
Type: files; Name: "{#ShortcutPrograms}\My Video Manager.lnk"
Type: files; Name: "{#ShortcutDesktop}\My Video Manager.lnk"
Type: files; Name: "{#ShortcutPrograms}\상영실.lnk"
Type: files; Name: "{#ShortcutDesktop}\상영실.lnk"

[Icons]
Name: "{#ShortcutPrograms}\{#AppDisplayName}"; Filename: "{app}\my-video-manager.exe"; WorkingDir: "{app}"; IconFilename: "{app}\my_video_manager\app.ico"
Name: "{#ShortcutDesktop}\{#AppDisplayName}"; Filename: "{app}\my-video-manager.exe"; WorkingDir: "{app}"; IconFilename: "{app}\my_video_manager\app.ico"; Tasks: desktopicon
; 옛 이름 또는 새 이름 바탕 화면 바로 가기가 이미 있던 사용자는 작업 선택과 무관하게(패치·조용한 설치 포함) 하나를 다시 만든다.
Name: "{#ShortcutDesktop}\{#AppDisplayName}"; Filename: "{app}\my-video-manager.exe"; WorkingDir: "{app}"; IconFilename: "{app}\my_video_manager\app.ico"; Check: HadDesktopShortcut

; 사용자 데이터(~/.my-video-manager 또는 --data-dir)는 설치 파일에 포함하지 않는다.

[Code]
#include "maintenance.iss"

var
  HadDesktopShortcutBeforeInstall: Boolean;
  UserDataRemovalRequested: Boolean;

function HadDesktopShortcut: Boolean;
begin
  Result := HadDesktopShortcutBeforeInstall;
end;

function ReadInstallRecord(var DisplayVersion, UninstallString: String): Boolean;
begin
  DisplayVersion := '';
  UninstallString := '';
#ifdef NoInstallRecord
  Result := False;
#else
  #define InstallRecordKey "Software\Microsoft\Windows\CurrentVersion\Uninstall\" + StringChange(SetupSetting("AppId"), "{{", "{") + "_is1"
  Result := RegKeyExists(HKCU, '{#InstallRecordKey}');
  RegQueryStringValue(HKCU, '{#InstallRecordKey}', 'DisplayVersion', DisplayVersion);
  RegQueryStringValue(HKCU, '{#InstallRecordKey}', 'UninstallString', UninstallString);
#endif
end;

function StartUninstaller(const UninstallString: String; var Failure: String): Boolean;
var
  Uninstaller: String;
  ErrorCode: Integer;
begin
  Result := False;
  Uninstaller := RemoveQuotes(Trim(UninstallString));
  if Uninstaller = '' then
    Failure := '설치 기록에 제거 프로그램 정보가 없습니다.'
  else if not FileExists(Uninstaller) then
    Failure := '제거 프로그램 파일이 없습니다.' + #13#10 + Uninstaller
  else if not Exec(Uninstaller, '', '', SW_SHOWNORMAL, ewNoWait, ErrorCode) then begin
    Failure := SysErrorMessage(ErrorCode);
    StringChangeEx(Failure, '%1', ExtractFileName(Uninstaller), True);
    Failure := '제거 프로그램을 실행하지 못했습니다.' + #13#10 + Failure + #13#10 + Uninstaller;
  end else
    Result := True;
end;

function ConfirmInstallOverExisting: Boolean;
var
  DisplayVersion, UninstallString, Failure: String;
  RecordFound: Boolean;
begin
  Result := True;
  RecordFound := ReadInstallRecord(DisplayVersion, UninstallString);
  if not OffersMaintenance({#defined(PatchInclude) ? "True" : "False"}, IsUnattended(WizardSilent), RecordFound,
     '{#AppVersion}', DisplayVersion) then Exit;
  case TaskDialogMsgBox('{#AppDisplayName} ' + DisplayVersion + ' 버전이 이미 설치되어 있습니다',
         '이 설치 파일의 버전은 {#AppVersion}입니다. 무엇을 할지 선택하세요.',
         mbConfirmation, MB_YESNOCANCEL, ['재설치(복구)' + #13#10 +
         '이 설치 파일로 다시 설치합니다. 사용자 데이터는 그대로 둡니다.', '제거' + #13#10 + '제거 프로그램을 엽니다.'], 0) of
    IDYES: Exit;
    IDNO: begin
      Result := False;
      if not StartUninstaller(UninstallString, Failure) then begin
        MsgBox('제거 프로그램을 실행할 수 없습니다.' + #13#10 + #13#10 + Failure, mbError, MB_OK);
        Result := TaskDialogMsgBox('재설치(복구)할까요?', '재설치(복구)하면 제거 프로그램도 다시 설치됩니다.',
          mbConfirmation, MB_OKCANCEL, ['재설치(복구)'], 0) = IDOK;
      end;
    end;
  else
    Result := False;
  end;
end;

function InitializeSetup: Boolean;
begin
  // [InstallDelete]가 옛 이름(My Video Manager·상영실) 바로 가기를 지우기 전에 바탕 화면 바로 가기가 있었는지 기억한다.
  // 패치·조용한 설치에서는 이전 작업 선택(UsePreviousTasks)에 기대지 않는다.
  HadDesktopShortcutBeforeInstall :=
    FileExists(ExpandConstant('{#ShortcutDesktop}\My Video Manager.lnk')) or
    FileExists(ExpandConstant('{#ShortcutDesktop}\상영실.lnk')) or
    FileExists(ExpandConstant('{#ShortcutDesktop}\{#AppDisplayName}.lnk'));
  Result := ConfirmInstallOverExisting;
end;

function UserDataGuardMessage(Guard: TUserDataGuard; const Folder: String): String;
begin
  case Guard of
    ugUnsafeProfile: Result := '사용자 프로필 폴더를 확인할 수 없어 사용자 데이터를 삭제할 수 없습니다.';
    ugAbsent: Result := '삭제할 사용자 데이터 폴더가 없습니다.';
    ugLinked: Result := '사용자 데이터 폴더가 다른 위치로 연결된 링크여서 삭제할 수 없습니다. 연결된 위치의 파일은 그대로 둡니다.';
  end;
  if Guard <> ugUnsafeProfile then Result := Result + #13#10 + #13#10 + Folder;
end;

function ConfirmUserDataRemoval: Boolean;
var
  Folder: String;
  Guard: TUserDataGuard;
begin
  Guard := InspectUserData(Folder);
  Result := Guard = ugRemovable;
  if Result then
    Result := MsgBox('시청 기록·하이라이트·태그·설정·캐시가 영구 삭제되며 되돌릴 수 없습니다.' + #13#10 +
      '원본 영상 파일은 유지됩니다.' + #13#10 + #13#10 + '삭제할 폴더:' + #13#10 + Folder + #13#10 + #13#10 +
      '사용자 데이터를 삭제할까요?', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES
  else
    MsgBox(UserDataGuardMessage(Guard, Folder), mbError, MB_OK);
end;

function ShowUninstallForm(var UserDataRemoval: Boolean): Boolean;
var
  Form: TSetupForm;
  Notice: TNewStaticText;
  RemoveData: TNewCheckBox;
  NextButton, CancelButton: TNewButton;
  Width: Integer;
  Refused: Boolean;
begin
  Form := CreateCustomForm();
  try
    Form.ClientWidth := ScaleX(460);
    Form.ClientHeight := ScaleY(150);
    Form.Caption := '{#AppDisplayName} 제거';

    Notice := TNewStaticText.Create(Form);
    Notice.Parent := Form;
    Notice.Left := ScaleX(16);
    Notice.Top := ScaleY(16);
    Notice.Width := Form.ClientWidth - ScaleX(32);
    Notice.AutoSize := False;
    Notice.WordWrap := True;
    Notice.Height := ScaleY(40);
    Notice.Caption := '{#AppDisplayName}을(를) 제거합니다.' + #13#10 + '사용자 데이터는 아래 항목을 선택할 때만 삭제합니다.';

    RemoveData := TNewCheckBox.Create(Form);
    RemoveData.Parent := Form;
    RemoveData.Left := ScaleX(16);
    RemoveData.Top := ScaleY(66);
    RemoveData.Width := Form.ClientWidth - ScaleX(32);
    RemoveData.Height := ScaleY(20);
    RemoveData.Caption := '사용자 데이터(시청 기록·하이라이트·태그·설정·캐시)도 함께 삭제';
    RemoveData.Checked := False;

    NextButton := TNewButton.Create(Form);
    NextButton.Parent := Form;
    NextButton.Caption := '다음';
    NextButton.ModalResult := mrOk;
    NextButton.Default := True;
    CancelButton := TNewButton.Create(Form);
    CancelButton.Parent := Form;
    CancelButton.Caption := '취소';
    CancelButton.ModalResult := mrCancel;
    CancelButton.Cancel := True;
    Width := Form.CalculateButtonWidth([NextButton.Caption, CancelButton.Caption]);
    NextButton.SetBounds(Form.ClientWidth - 2 * Width - ScaleX(22), Form.ClientHeight - ScaleY(39), Width, ScaleY(23));
    CancelButton.SetBounds(Form.ClientWidth - Width - ScaleX(16), Form.ClientHeight - ScaleY(39), Width, ScaleY(23));
    Form.ActiveControl := NextButton;

    repeat
      UserDataRemoval := False;
      Refused := False;
      Result := Form.ShowModal() = mrOk;
      if Result and RemoveData.Checked then begin
        UserDataRemoval := ConfirmUserDataRemoval;
        Refused := not UserDataRemoval;
        RemoveData.Checked := False;
      end;
    until not Refused;
  finally
    Form.Free();
  end;
end;

function InitializeUninstall: Boolean;
begin
  Result := True;
  UserDataRemovalRequested := False;
  if not IsUnattended(UninstallSilent) then Result := ShowUninstallForm(UserDataRemovalRequested);
end;

function UserDataKeptMessage(const InstallFolder: String): String;
var
  DataFolder: String;
begin
  Result := '설치 폴더에 파일이 남아 있어' + #13#10 + '사용자 데이터를 삭제하지 않았습니다.' + #13#10 + #13#10 +
    '설치 폴더:' + #13#10 + InstallFolder;
  if UserDataFolder(UserProfileDirectory, DataFolder) then
    Result := Result + #13#10 + #13#10 + '사용자 데이터 폴더:' + #13#10 + DataFolder;
  Result := Result + #13#10 + #13#10 + '설치 폴더에는 직접 넣은 파일이 있을 수 있습니다.' + #13#10 +
    '남은 파일을 확인하고, 앱 파일이 남아 있으면' + #13#10 + '앱을 완전히 종료한 뒤 그 파일만 삭제하세요.' + #13#10 + #13#10 +
    '사용자 데이터 폴더는' + #13#10 + '데이터를 지우려는 경우에만 삭제하세요.';
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Folder: String;
  Guard: TUserDataGuard;
begin
  if (CurUninstallStep <> usPostUninstall) or not UserDataRemovalRequested then Exit;
  if ProgramFilesRemain(ExpandConstant('{app}')) then begin
    MsgBox(UserDataKeptMessage(ExpandConstant('{app}')), mbError, MB_OK);
    Exit;
  end;
  case RemoveUserData(Folder, Guard) of
    urRefused: MsgBox(UserDataGuardMessage(Guard, Folder), mbError, MB_OK);
    urLeftover: MsgBox('사용자 데이터 일부를 삭제하지 못했습니다. 남은 폴더를 직접 삭제하세요.' + #13#10 + #13#10 + Folder,
      mbError, MB_OK);
  end;
end;

#ifdef PatchInclude
#include "patch-validation.iss"
#endif
