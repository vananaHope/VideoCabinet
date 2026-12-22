; installer/maintenance.iss의 함수를 설치 없이 불러 결과를 파일로 쓰는 시험용 스크립트.
; tests/test_installer_maintenance.py가 컴파일해 /VERYSILENT /Cases=<파일> /Results=<파일>로 실행한다.
; 사용자 데이터를 지우는 remove는 컴파일할 때 받은 MaintenanceTestProfile 아래만 본다.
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

function UserDataStateName(State: TUserDataState): String;
begin
  case State of
    udRemovable: Result := 'removable';
    udUnsafeProfile: Result := 'unsafe-profile';
    udAbsent: Result := 'absent';
    udLinked: Result := 'linked';
    udRemoved: Result := 'removed';
  else
    Result := 'leftover';
  end;
end;

function YesNo(Value: Boolean): String;
begin
  if Value then Result := 'yes' else Result := 'no';
end;

function Evaluate(Line: String): String;
var
  Name, First, Second: String;
  Patch, Unattended, Found: Boolean;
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
  else if Name = 'folder' then
    Result := UserDataFolder(NextField(Line))
  else if Name = 'guard' then begin
    First := NextField(Line);
    Found := NextFlag(Line);
    Result := UserDataStateName(UserDataGuard(First, Found, StrToInt(NextField(Line))));
  end else if Name = 'remove' then begin
    Second := UserDataStateName(RemoveUserData(First));
    Result := Second + #9 + First;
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
