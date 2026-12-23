#ifndef MaintenanceTestProfile
  #error MaintenanceTestProfile is required. The probe never reads USERPROFILE.
#endif
#ifndef ProbeOutput
  #error ProbeOutput is required.
#endif

[Setup]
AppName=VideoCabinet maintenance probe
AppVersion=0
CreateAppDir=no
Uninstallable=no
CreateUninstallRegKey=no
PrivilegesRequired=lowest
OutputDir={#ProbeOutput}
OutputBaseFilename=maintenance-probe

#ifdef ProbeDialogFontSize
[LangOptions]
DialogFontSize={#ProbeDialogFontSize}
#endif

[Code]
#include "..\..\installer\maintenance.iss"

function NextField(var Line: String): String;
var
  Tab: Integer;
begin
  Tab := Pos(#9, Line);
  if Tab = 0 then Tab := Length(Line) + 1;
  Result := Copy(Line, 1, Tab - 1);
  Line := Copy(Line, Tab + 1, Length(Line));
end;

function NextFlag(var Line: String): Boolean;
begin
  Result := NextField(Line) = '1';
end;

function VersionOrderName(Order: TVersionOrder): String;
begin
  case Order of
    voOlder: Result := 'older';
    voSame: Result := 'same';
    voNewer: Result := 'newer';
  else
    Result := 'incomparable';
  end;
end;

function UserDataGuardName(Guard: TUserDataGuard): String;
begin
  case Guard of
    ugRemovable: Result := 'removable';
    ugUnsafeProfile: Result := 'unsafe-profile';
    ugAbsent: Result := 'absent';
  else
    Result := 'linked';
  end;
end;

function YesNo(Value: Boolean): String;
begin
  if Value then Result := 'yes' else Result := 'no';
end;

function Evaluate(Line: String): String;
var
  Name, First, Second: String;
  Patch, Unattended, ProfileSafe, Found: Boolean;
  Guard: TUserDataGuard;
  Width, Height: Integer;
  Form: TSetupForm;
begin
  Name := NextField(Line);
  if Name = 'version' then begin
    First := NextField(Line);
    Result := VersionOrderName(CompareVersions(First, NextField(Line)));
  end else if Name = 'offer' then begin
    Patch := NextFlag(Line);
    Unattended := NextFlag(Line);
    Found := NextFlag(Line);
    First := NextField(Line);
    Result := YesNo(OffersMaintenance(Patch, Unattended, Found, First, NextField(Line)));
  end else if Name = 'unattended' then
    Result := YesNo(IsUnattended(NextFlag(Line)))
  else if Name = 'program-files-remain' then
    Result := YesNo(ProgramFilesRemain(NextField(Line)))
  else if Name = 'folder' then begin
    if UserDataFolder(NextField(Line), First) then Result := First else Result := 'unsafe';
  end else if Name = 'guard' then begin
    ProfileSafe := NextFlag(Line);
    Found := NextFlag(Line);
    Result := UserDataGuardName(UserDataGuard(ProfileSafe, Found, StrToInt(NextField(Line))));
  end else if Name = 'remove' then begin
    case RemoveUserData(First, Guard) of
      urRemoved: Second := 'removed';
      urLeftover: Second := 'leftover';
    else
      Second := UserDataGuardName(Guard);
    end;
    Result := Second + #9 + First;
  end else if Name = 'form-size' then begin
    Width := StrToInt(NextField(Line));
    Height := StrToInt(NextField(Line));
    Form := CreateSizedForm(Width, Height);
    try
      Result := Format('%dx%d', [ScaleX(Width), ScaleY(Height)]) + #9 + Format('%dx%d', [Form.ClientWidth, Form.ClientHeight]);
    finally
      Form.Free();
    end;
  end else
    RaiseException('Unknown probe case: ' + Name);
end;

function InitializeSetup: Boolean;
var
  Cases, Results: TArrayOfString;
  I: Integer;
begin
  Result := False;
  try
    if not LoadStringsFromFile(ExpandConstant('{param:Cases}'), Cases) then RaiseException('Cannot read cases');
    SetArrayLength(Results, GetArrayLength(Cases));
    for I := 0 to GetArrayLength(Cases) - 1 do Results[I] := Evaluate(Cases[I]);
  except
    SetArrayLength(Results, 1);
    Results[0] := 'error' + #9 + GetExceptionMessage;
  end;
  SaveStringsToUTF8File(ExpandConstant('{param:Results}'), Results, False);
end;
