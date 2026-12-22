type
  TVersionOrder = (voIncomparable, voOlder, voSame, voNewer);
  TUserDataGuard = (ugRemovable, ugUnsafeProfile, ugAbsent, ugLinked);
  TUserDataRemoval = (urRemoved, urLeftover, urRefused);

const
  UserDataFolderName = '.my-video-manager';
  ReparsePointAttribute = $400;
  MaxVersionSegment = 65535;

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
      if Segments[Index] > MaxVersionSegment then Exit;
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

function IsUnattended(Silent: Boolean): Boolean;
var
  I: Integer;
begin
  Result := Silent;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), '/SUPPRESSMSGBOXES') = 0 then Result := True;
end;

function IsFolderBelowDriveRoot(const Path: String): Boolean;
begin
  Result := False;
  if (Length(Path) < 4) or (Path[2] <> ':') or (Path[3] <> '\') then Exit;
  Result := ((Path[1] >= 'A') and (Path[1] <= 'Z')) or ((Path[1] >= 'a') and (Path[1] <= 'z'));
end;

function UserDataFolder(const Profile: String; var Folder: String): Boolean;
begin
  Result := False;
  Folder := '';
  if not IsFolderBelowDriveRoot(RemoveBackslash(Profile)) then Exit;
  Folder := RemoveBackslash(Profile) + '\' + UserDataFolderName;
  Result := ExpandFileName(Folder) = Folder;
  if not Result then Folder := '';
end;

function UserDataGuard(ProfileSafe, Found: Boolean; Attributes: Cardinal): TUserDataGuard;
begin
  if not ProfileSafe then
    Result := ugUnsafeProfile
  else if not Found or ((Attributes and FILE_ATTRIBUTE_DIRECTORY) = 0) then
    Result := ugAbsent
  else if (Attributes and ReparsePointAttribute) <> 0 then
    Result := ugLinked
  else
    Result := ugRemovable;
end;

function FolderHoldsFiles(const Folder: String): Boolean;
var
  Entry: TFindRec;
begin
  Result := True;
  if not FindFirst(AddBackslash(Folder) + '*', Entry) then Exit;
  try
    Result := False;
    repeat
      if (Entry.Name <> '.') and (Entry.Name <> '..') then
        Result := ((Entry.Attributes and FILE_ATTRIBUTE_DIRECTORY) = 0) or
          ((Entry.Attributes and ReparsePointAttribute) <> 0) or FolderHoldsFiles(AddBackslash(Folder) + Entry.Name);
    until Result or not FindNext(Entry);
  finally
    FindClose(Entry);
  end;
end;

function ProgramFilesRemain(const InstallFolder: String): Boolean;
begin
  if DirExists(InstallFolder) then
    Result := FolderHoldsFiles(InstallFolder)
  else
    Result := FileExists(InstallFolder);
end;

function UserProfileDirectory: String;
begin
#ifdef MaintenanceTestProfile
  Result := '{#MaintenanceTestProfile}';
#else
  Result := GetEnv('USERPROFILE');
#endif
end;

function InspectUserData(var Folder: String): TUserDataGuard;
var
  Entry: TFindRec;
  ProfileSafe, Found: Boolean;
  Attributes: Cardinal;
begin
  ProfileSafe := UserDataFolder(UserProfileDirectory, Folder);
  Attributes := 0;
  Found := ProfileSafe and FindFirst(Folder, Entry);
  if Found then begin
    Attributes := Entry.Attributes;
    FindClose(Entry);
  end;
  Result := UserDataGuard(ProfileSafe, Found, Attributes);
end;

// DelTree는 안쪽의 junction·symlink를 따라 들어가지 않고 링크만 없앤다.
function RemoveUserData(var Folder: String; var Guard: TUserDataGuard): TUserDataRemoval;
begin
  Result := urRefused;
  Guard := InspectUserData(Folder);
  if Guard <> ugRemovable then Exit;
  DelTree(Folder, True, True, True);
  if DirExists(Folder) then Result := urLeftover else Result := urRemoved;
end;

function CreateSizedForm(const UnscaledWidth, UnscaledHeight: Integer): TSetupForm;
begin
#if Ver >= 0x06060000
  Result := CreateCustomForm(UnscaledWidth, UnscaledHeight, True, True);
#else
  Result := CreateCustomForm();
  Result.ClientWidth := ScaleX(UnscaledWidth);
  Result.ClientHeight := ScaleY(UnscaledHeight);
#endif
end;
