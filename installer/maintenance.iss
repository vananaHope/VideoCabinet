// 이미 설치된 PC에서 설치 파일을 다시 실행했을 때의 선택 화면과, 제거할 때 사용자 데이터를 지울지를 판단한다.
// 화면은 띄우지 않는다. my-video-manager.iss의 [Code] 섹션 안에서 #include되므로 여기서 [Code] 헤더를 다시 열지 않는다.
// tests/fixtures/installer_maintenance_probe.iss가 같은 파일을 include해 함수를 직접 부른다.
type
  // 왼쪽 버전이 오른쪽 버전보다 이전인지, 같은지, 새것인지. 숫자로 읽을 수 없는 버전이 끼면 비교하지 못한다.
  TVersionOrder = (voIncomparable, voOlder, voSame, voNewer);
  // 사용자 데이터 폴더를 지워도 되는지(udRemovable부터 udLinked)와 지운 결과(udRemoved, udLeftover).
  TUserDataState = (udRemovable, udUnsafeProfile, udAbsent, udLinked, udRemoved, udLeftover);

const
  UserDataFolderName = '.my-video-manager';
  ReparsePointAttribute = $400;

// major.minor.patch[.build] 모양의 숫자 세그먼트 1~4개만 읽는다. 빠진 뒤쪽 세그먼트는 0이다.
// 세그먼트는 Windows 버전 숫자 범위(0~65535)여야 한다.
function ParseVersion(const Text: String; var Segments: TArrayOfInteger): Boolean;
var
  I, Index, Digits: Integer;
begin
  Result := False;
  SetArrayLength(Segments, 4);
  for Index := 0 to 3 do Segments[Index] := 0;
  Index := 0;
  Digits := 0;
  for I := 1 to Length(Text) do begin
    if Text[I] = '.' then begin
      if (Digits = 0) or (Index = 3) then Exit;
      Index := Index + 1;
      Digits := 0;
    end else begin
      if (Text[I] < '0') or (Text[I] > '9') then Exit;
      Segments[Index] := Segments[Index] * 10 + Ord(Text[I]) - Ord('0');
      if Segments[Index] > 65535 then Exit;
      Digits := Digits + 1;
    end;
  end;
  Result := Digits > 0;
end;

function CompareVersions(const Left, Right: String): TVersionOrder;
var
  LeftSegments, RightSegments: TArrayOfInteger;
  I: Integer;
begin
  Result := voIncomparable;
  if not ParseVersion(Left, LeftSegments) or not ParseVersion(Right, RightSegments) then Exit;
  Result := voSame;
  for I := 0 to 3 do
    if LeftSegments[I] <> RightSegments[I] then begin
      if LeftSegments[I] < RightSegments[I] then Result := voOlder else Result := voNewer;
      Exit;
    end;
end;

// 전체 설치 파일을 대화형으로 실행했고 설치 기록의 버전이 이 설치 파일과 같거나 더 높을 때만 선택 화면을 보인다.
// 비교할 수 없는 버전이면 묻지 않고 지금까지처럼 설치를 이어 간다.
function OffersMaintenance(PatchInstaller, Unattended, RecordFound: Boolean;
  const SetupVersion, InstalledVersion: String): Boolean;
var
  Order: TVersionOrder;
begin
  Result := False;
  if PatchInstaller or Unattended or not RecordFound then Exit;
  Order := CompareVersions(SetupVersion, InstalledVersion);
  Result := (Order = voOlder) or (Order = voSame);
end;

// 사람이 화면을 보고 있지 않은 실행. 앱 내 업데이트(update_install.py의 INSTALLER_ARGUMENTS)가 여기에 든다.
function IsUnattended(Silent: Boolean): Boolean;
var
  I: Integer;
begin
  Result := Silent;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), '/SUPPRESSMSGBOXES') = 0 then Result := True;
end;

// 프로필 폴더 아래의 사용자 데이터 폴더. 프로필이 X:\... 모양의 절대 경로가 아니거나 드라이브 루트이거나,
// 정규화했을 때 다른 곳을 가리키면('..' 등) 빈 문자열을 돌려준다.
function UserDataFolder(const Profile: String): String;
var
  Folder: String;
begin
  Result := '';
  Folder := RemoveBackslash(Profile);
  if (Length(Folder) < 4) or (Folder[2] <> ':') or (Folder[3] <> '\') then Exit;
  if not (((Folder[1] >= 'A') and (Folder[1] <= 'Z')) or ((Folder[1] >= 'a') and (Folder[1] <= 'z'))) then Exit;
  Folder := Folder + '\' + UserDataFolderName;
  if ExpandFileName(Folder) <> Folder then Exit;
  Result := Folder;
end;

// 실제 폴더일 때만 지울 수 있다. junction·symlink이면 연결된 곳을 지우지 않도록 막는다.
function UserDataGuard(const Folder: String; Found: Boolean; Attributes: Cardinal): TUserDataState;
begin
  if Folder = '' then
    Result := udUnsafeProfile
  else if not Found or ((Attributes and FILE_ATTRIBUTE_DIRECTORY) = 0) then
    Result := udAbsent
  else if (Attributes and ReparsePointAttribute) <> 0 then
    Result := udLinked
  else
    Result := udRemovable;
end;

function UserProfileDirectory: String;
begin
#ifdef MaintenanceTestProfile
  Result := '{#MaintenanceTestProfile}';
#else
  Result := GetEnv('USERPROFILE');
#endif
end;

function InspectUserData(var Folder: String): TUserDataState;
var
  Entry: TFindRec;
  Found: Boolean;
  Attributes: Cardinal;
begin
  Folder := UserDataFolder(UserProfileDirectory);
  Attributes := 0;
  Found := (Folder <> '') and FindFirst(Folder, Entry);
  if Found then begin
    Attributes := Entry.Attributes;
    FindClose(Entry);
  end;
  Result := UserDataGuard(Folder, Found, Attributes);
end;

// 지우기 직전에 다시 확인하고 <프로필>\.my-video-manager 하나만 지운다. --data-dir 폴더와 원본 영상은 건드리지 않는다.
// DelTree는 안쪽의 junction·symlink를 따라 들어가지 않고 링크만 없앤다.
function RemoveUserData(var Folder: String): TUserDataState;
begin
  Result := InspectUserData(Folder);
  if Result <> udRemovable then Exit;
  DelTree(Folder, True, True, True);
  if DirExists(Folder) then Result := udLeftover else Result := udRemoved;
end;
