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

; 설치 기록 선택 화면·제거·사용자 데이터 삭제를 실제로 돌려 보는 시험 빌드
; (tests/test_installer_maintenance.py, scripts/check_installer_maintenance.py).
; 시험 전용 AppId와 사용자 프로필 역할의 임시 폴더를 함께 받아, 제거 키 이름·기본 설치 폴더·사용자 데이터 폴더의 부모가
; 모두 이 값에서 나온다. 제품의 제거 키와 실제 프로필은 쓰지 않는다. build.ps1은 이 define을 전달하지 않는다.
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
  #ifdef MaintenanceTestAppId
Uninstallable=yes
  #else
Uninstallable=no
CreateUninstallRegKey=no
  #endif
UsePreviousAppDir=no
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

; 언어가 하나라 언어 선택 창은 뜨지 않는다. Korean.isl은 Inno Setup 6.5.4가 늘 함께 설치한다.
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
; [UninstallDelete]를 두지 않아 업데이트 후에도, 제거 후에도 사용자 데이터가 남는다.
; 대화형 제거에서 사용자가 고르고 한 번 더 확인했을 때만 [Code]가 ~/.my-video-manager를 지운다.

[Code]
#include "maintenance.iss"

var
  HadDesktopShortcutBeforeInstall: Boolean;
  UserDataRemovalRequested: Boolean;

function HadDesktopShortcut: Boolean;
begin
  Result := HadDesktopShortcutBeforeInstall;
end;

// 이 설치 파일이 남기는 설치 기록(제거 키)을 읽는다. 기본 격리 설치 테스트는 기록을 남기지 않으므로 읽지도 않는다
// (같은 AppId를 쓰는 이 PC의 실제 설치 기록과 섞이지 않는다).
function ReadInstallRecord(var DisplayVersion, UninstallString: String): Boolean;
begin
  DisplayVersion := '';
  UninstallString := '';
#if defined(IsolatedTest) && !defined(MaintenanceTestAppId)
  Result := False;
#else
  #define InstallRecordKey "Software\Microsoft\Windows\CurrentVersion\Uninstall\" + StringChange(SetupSetting("AppId"), "{{", "{") + "_is1"
  Result := RegKeyExists(HKCU, '{#InstallRecordKey}');
  RegQueryStringValue(HKCU, '{#InstallRecordKey}', 'DisplayVersion', DisplayVersion);
  RegQueryStringValue(HKCU, '{#InstallRecordKey}', 'UninstallString', UninstallString);
#endif
end;

// 설치 기록의 제거 프로그램을 대화형으로(무인 인자 없이) 띄운다. 띄우지 못하면 이유를 돌려준다.
function StartUninstaller(const UninstallString: String): String;
var
  Uninstaller: String;
  ErrorCode: Integer;
begin
  Result := '';
  Uninstaller := RemoveQuotes(Trim(UninstallString));
  if Uninstaller = '' then
    Result := '설치 기록에 제거 프로그램 정보가 없습니다.'
  else if not FileExists(Uninstaller) then
    Result := '제거 프로그램 파일이 없습니다.' + #13#10 + Uninstaller
  else if not Exec(Uninstaller, '', '', SW_SHOWNORMAL, ewNoWait, ErrorCode) then begin
    Result := SysErrorMessage(ErrorCode);
    StringChangeEx(Result, '%1', ExtractFileName(Uninstaller), True);
    Result := '제거 프로그램을 실행하지 못했습니다.' + #13#10 + Result + #13#10 + Uninstaller;
  end;
end;

// 같은 버전이나 더 높은 버전이 이미 설치돼 있으면 무엇을 할지 묻는다. 설치를 이어 갈 때만 True를 돌려준다.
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
      Failure := StartUninstaller(UninstallString);
      Result := False;
      if Failure <> '' then begin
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

function UserDataMessage(State: TUserDataState; const Folder: String): String;
begin
  case State of
    udUnsafeProfile: Result := '사용자 프로필 폴더를 확인할 수 없어 사용자 데이터를 삭제할 수 없습니다.';
    udAbsent: Result := '삭제할 사용자 데이터 폴더가 없습니다.';
    udLinked: Result := '사용자 데이터 폴더가 다른 위치로 연결된 링크여서 삭제할 수 없습니다. 연결된 위치의 파일은 그대로 둡니다.';
  else
    Result := '사용자 데이터 일부를 삭제하지 못했습니다. 남은 폴더를 직접 삭제하세요.';
  end;
  if Folder <> '' then Result := Result + #13#10 + #13#10 + Folder;
end;

// 사용자 데이터를 지우기 전의 2차 확인. 기본 단추는 아니요다.
function ConfirmUserDataRemoval: Boolean;
var
  Folder: String;
  State: TUserDataState;
begin
  State := InspectUserData(Folder);
  Result := State = udRemovable;
  if Result then
    Result := MsgBox('시청 기록·하이라이트·태그·설정·캐시가 영구 삭제되며 되돌릴 수 없습니다.' + #13#10 +
      '원본 영상 파일은 유지됩니다.' + #13#10 + #13#10 + '삭제할 폴더:' + #13#10 + Folder + #13#10 + #13#10 +
      '사용자 데이터를 삭제할까요?', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES
  else
    MsgBox(UserDataMessage(State, Folder), mbError, MB_OK);
end;

// 제거를 시작하기 전에 사용자 데이터도 지울지 묻는다. 제거를 이어 갈 때만 True를 돌려준다.
function AskUserDataRemoval: Boolean;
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
      Refused := False;
      Result := Form.ShowModal() = mrOk;
      if Result and RemoveData.Checked then begin
        UserDataRemovalRequested := ConfirmUserDataRemoval;
        Refused := not UserDataRemovalRequested;
        RemoveData.Checked := False;
      end;
    until not Refused;
  finally
    Form.Free();
  end;
end;

// 무인 제거는 묻지 않고 사용자 데이터를 지우지 않는다. 사용자 데이터를 지우게 하는 명령줄 인자는 없다.
function InitializeUninstall: Boolean;
begin
  Result := True;
  UserDataRemovalRequested := False;
  if not IsUnattended(UninstallSilent) then Result := AskUserDataRemoval;
end;

// 제거가 실제로 끝난 뒤에만 사용자 데이터를 지운다. 실행 파일이 남았으면(앱 실행 중 등) 제거가 끝나지 않은 것으로 본다.
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Folder: String;
  State: TUserDataState;
begin
  if (CurUninstallStep <> usPostUninstall) or not UserDataRemovalRequested then Exit;
  if FileExists(ExpandConstant('{app}\my-video-manager.exe')) then begin
    MsgBox('{#AppDisplayName} 실행 파일이 남아 있어 제거를 끝내지 못했습니다. 앱이 실행 중인지 확인하세요.' + #13#10 +
      '사용자 데이터는 삭제하지 않았습니다.', mbError, MB_OK);
    Exit;
  end;
  State := RemoveUserData(Folder);
  if State <> udRemoved then MsgBox(UserDataMessage(State, Folder), mbError, MB_OK);
end;

#ifdef PatchInclude
#include "patch-validation.iss"
#endif
