param(
    [Parameter(Mandatory = $true)][string]$Version,
    [switch]$DryRun,
    [switch]$Build,
    # 급할 때만: 발행 전 전체 테스트를 건너뛴다.
    [switch]$SkipTests,
    # 비상 전체 설치 전용: CI 공식 python.org 3.10.11 빌드와 다른 3.10.11 배포본(예: uv 관리)을 허용한다.
    [switch]$AllowDifferentPythonBuild,
    [string]$PrivateKey = '',
    # 기본값은 src/my_video_manager/app_version.py의 RELEASE_REPOSITORY와 같아야 한다(테스트가 검사).
    [string]$ReleaseRepository = 'vananaHope/VideoCabinet'
)
# Windows PowerShell 5.1은 이 인코딩으로 git의 UTF-8 출력을 해독한다.
$OriginalOutputEncoding = [Console]::OutputEncoding
$SigningPassword = $null
try {
    [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
    $ErrorActionPreference = 'Stop'
    if (-not $DryRun -and $env:MVM_UPDATE_SIGNING_PASSWORD) {
        $SigningPassword = ConvertTo-SecureString $env:MVM_UPDATE_SIGNING_PASSWORD -AsPlainText -Force
        Remove-Item Env:MVM_UPDATE_SIGNING_PASSWORD
    }
    Set-Location (Join-Path $PSScriptRoot '..')

    function Get-Git([string[]]$Arguments) {
        # Windows PowerShell 5.1의 재지정된 stderr 경고는 종료 코드로 판정한다.
        $ErrorActionPreference = 'Continue'
        $Result = & git @Arguments
        if ($LASTEXITCODE -ne 0) { throw "git $($Arguments -join ' ') 실패 ($LASTEXITCODE)" }
        return ($Result -join "`n").Trim()
    }
    function Get-IndexBlobOid([string]$RelativePath) {
        $SavedPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            $Result = & git rev-parse --verify --quiet ":$RelativePath" 2>$null
            if ($LASTEXITCODE -ne 0) { return $null }
            return ($Result -join "`n").Trim()
        } finally { $ErrorActionPreference = $SavedPreference }
    }
    function Get-BytesBlobOid([string]$RelativePath, [byte[]]$Bytes) {
        $GitExecutable = (Get-Command git -CommandType Application | Select-Object -First 1).Source
        $Psi = New-Object Diagnostics.ProcessStartInfo
        $Psi.FileName = $GitExecutable
        $Psi.Arguments = "hash-object --stdin --path=$RelativePath"
        $Psi.WorkingDirectory = (Get-Location).Path
        $Psi.UseShellExecute = $false
        $Psi.RedirectStandardInput = $true
        $Psi.RedirectStandardOutput = $true
        $Psi.RedirectStandardError = $true
        $Psi.StandardOutputEncoding = New-Object Text.UTF8Encoding($false)
        $Psi.StandardErrorEncoding = New-Object Text.UTF8Encoding($false)
        # Windows PowerShell 5.1(.NET Framework)에서 콘솔 입력 인코딩이 BOM 포함 UTF-8(CP65001)이면
        # Process.Start가 StandardInput 생성 시 UTF-8 BOM을 선두에 주입하므로 일시적으로 BOM 없는 UTF-8로 전환한다.
        $OriginalInputEncoding = $null
        if ([Console]::InputEncoding.GetPreamble().Length -gt 0) {
            $OriginalInputEncoding = [Console]::InputEncoding
            [Console]::InputEncoding = New-Object Text.UTF8Encoding($false)
        }
        $Process = $null
        try {
            $Process = [Diagnostics.Process]::Start($Psi)
            $StdoutTask = $Process.StandardOutput.ReadToEndAsync()
            $StderrTask = $Process.StandardError.ReadToEndAsync()
            $Process.StandardInput.BaseStream.Write($Bytes, 0, $Bytes.Length)
            $Process.StandardInput.BaseStream.Close()
            $Process.WaitForExit()
            $Stdout = $StdoutTask.GetAwaiter().GetResult().Trim()
            $Stderr = $StderrTask.GetAwaiter().GetResult().Trim()
            if ($Process.ExitCode -ne 0) {
                throw "git hash-object --stdin --path=$RelativePath 실패 ($($Process.ExitCode)): $Stderr"
            }
            return $Stdout
        } finally {
            if ($Process) { $Process.Dispose() }
            if ($null -ne $OriginalInputEncoding) { [Console]::InputEncoding = $OriginalInputEncoding }
        }
    }
    function Restore-ManagedFile([string]$BaseCommit, [string]$RelativePath, [string]$FullPath, [byte[]]$ExpectedBytes, [string]$ExpectedOid, [bool]$StagedByScript) {
        $WorktreeMatches = $null -ne $ExpectedBytes -and
            (Test-Path -LiteralPath $FullPath -PathType Leaf) -and
            [System.Linq.Enumerable]::SequenceEqual([IO.File]::ReadAllBytes($FullPath), $ExpectedBytes)
        $IndexMatchesScript = $StagedByScript -and
            $null -ne $ExpectedOid -and
            ((Get-IndexBlobOid $RelativePath) -ceq $ExpectedOid)
        if ($WorktreeMatches -and $IndexMatchesScript) {
            Get-Git @('restore', '--source', $BaseCommit, '--staged', '--worktree', '--', $RelativePath) | Write-Host
        } elseif ($WorktreeMatches) {
            Get-Git @('restore', '--source', $BaseCommit, '--worktree', '--', $RelativePath) | Write-Host
        } elseif ($IndexMatchesScript) {
            Get-Git @('reset', '--quiet', 'HEAD', '--', $RelativePath) | Out-Null
        }
    }
    function Invoke-Uv([string[]]$Arguments) {
        $ErrorActionPreference = 'Continue'
        & uv @Arguments
        if ($LASTEXITCODE -ne 0) { throw "uv $($Arguments -join ' ') 실패 ($LASTEXITCODE)" }
    }

    $Python = Join-Path (Get-Location) '.venv/Scripts/python.exe'
    function Get-Metadata([string[]]$Arguments) {
        $ErrorActionPreference = 'Continue'
        $PasswordPointer = [IntPtr]::Zero
        try {
            if ($SigningPassword -and $Arguments[0] -in @('preflight', 'sign')) {
                $PasswordPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($SigningPassword)
                $env:MVM_UPDATE_SIGNING_PASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($PasswordPointer)
            }
            $Result = & $Python -X utf8 "$PSScriptRoot/release_metadata.py" @Arguments
            if ($LASTEXITCODE -ne 0) { throw '릴리스 메타데이터 검사에 실패했습니다. 위 원인을 확인하세요.' }
            return ($Result -join "`n" | ConvertFrom-Json)
        } finally {
            if (-not $DryRun) { Remove-Item Env:MVM_UPDATE_SIGNING_PASSWORD -ErrorAction SilentlyContinue }
            if ($PasswordPointer -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($PasswordPointer) }
        }
    }
    function Get-PatchPlan {
        $Arguments = @('plan', '--directory', $AppDirectory)
        if ($Previous.runtime_fingerprint) { $Arguments += @('--previous-fingerprint', $Previous.runtime_fingerprint) }
        if ($DryRun -and -not $Build) { $Arguments += '--allow-missing' }
        return Get-Metadata $Arguments
    }
    function Show-AssetPlan($Plan) {
        Write-Host "이전 Release: $($Previous.tag), $($Previous.reason)"
        Write-Host "이전 지문: $(if ($Previous.runtime_fingerprint) { $Previous.runtime_fingerprint } else { '없음/신뢰할 수 없음' })"
        Write-Host "새 지문: $(if ($Plan.runtime_fingerprint) { $Plan.runtime_fingerprint } else { '미정' })"
        if ($Previous.authentication -eq 'none') { Write-Host '첫 릴리스: 패치 없음, 전체 설치만' }
        Write-Host "패치 가능: $(if ($null -eq $Plan.patch_available) { '미정' } else { $Plan.patch_available }) — $($Plan.reason)"
        Write-Host '생성·업로드 자산:'
        foreach ($Asset in @($Installer, $Checksum, $Manifest, $Signature)) { Write-Host "  $Asset" }
        if ($Plan.patch_available) { Write-Host "  $PatchInstaller" }
        elseif ($null -eq $Plan.patch_available) { Write-Host "  조건부: $PatchInstaller (빌드 후 지문 일치 때만)" }
        else { Write-Host "패치 생성·업로드 제외: $PatchInstaller" }
    }

    if ($Version -notmatch '^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$') {
        throw '버전은 x.y.z 형식이어야 합니다.'
    }
    if ($Build -and -not $DryRun) { throw '-Build는 -DryRun과 함께만 사용합니다.' }
    if ($ReleaseRepository -notmatch '^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$') { throw 'Release 저장소는 owner/name 형식이어야 합니다.' }
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw 'scripts/setup.ps1로 Python 환경을 먼저 준비하세요.' }
    foreach ($Tool in @('git', 'gh', 'uv')) {
        if (-not (Get-Command $Tool -ErrorAction SilentlyContinue)) {
            throw "$Tool 도구가 필요합니다. Git for Windows, GitHub CLI(gh auth login), uv를 먼저 준비하세요."
        }
    }
    $PythonCheckArgs = @('check-python-version')
    if ($AllowDifferentPythonBuild) { $PythonCheckArgs += '--allow-non-ci-build' }
    $PythonCheck = Get-Metadata $PythonCheckArgs
    $DisablePatchForPythonBuild = ($PythonCheck.ci_build_matched -eq $false)
    if ($DisablePatchForPythonBuild) {
        Write-Warning '현재 Python 배포본이 CI 공식 python.org 빌드와 달라 runtime_fingerprint가 달라집니다. 패치 대신 전체 설치 전용으로 발행됩니다.'
    }
    $LockPath = Join-Path (Get-Location) 'uv.lock'
    if (-not (Test-Path -LiteralPath $LockPath -PathType Leaf)) {
        throw 'uv.lock 파일이 없습니다. uv lock을 먼저 실행하세요.'
    }

    # 1. 읽기 전용 검사. dry-run에서는 fetch로 원격 추적 ref조차 바꾸지 않는다.
    if ((Get-Git @('symbolic-ref', '--quiet', '--short', 'HEAD')) -ne 'main') {
        throw 'main 브랜치에서만 릴리스할 수 있습니다.'
    }
    if (Get-Git @('status', '--porcelain', '--untracked-files=all')) {
        throw '작업 트리가 깨끗하지 않습니다. 변경과 추적하지 않는 파일을 먼저 정리하세요.'
    }
    $HeadCommit = Get-Git @('rev-parse', 'HEAD')
    $TrackingCommit = Get-Git @('rev-parse', 'refs/remotes/origin/main')
    $RemoteMain = Get-Git @('ls-remote', 'origin', 'refs/heads/main')
    if (-not $RemoteMain -or $HeadCommit -ne $TrackingCommit -or ($RemoteMain -split '\s+')[0] -ne $HeadCommit) {
        throw 'main이 origin/main 및 원격 main과 같지 않습니다. 먼저 동기화하세요.'
    }
    $Tag = "v$Version"
    if (Get-Git @('tag', '--list', $Tag)) { throw "이미 있는 태그입니다: $Tag" }
    if (Get-Git @('ls-remote', '--tags', 'origin', "refs/tags/$Tag")) { throw "원격에 이미 있는 태그입니다: $Tag" }
    # origin에는 버전 커밋과 태그를 push하고, Release 조회·이전 매니페스트·자산 게시는 Release 저장소에서 한다.
    $Repository = $ReleaseRepository

    # 저장소 접근 실패를 Release 없음(404)으로 오인하지 않는다.
    & gh api "repos/$Repository" --hostname github.com --silent
    if ($LASTEXITCODE -ne 0) { throw 'GitHub 저장소에 접근할 수 없습니다. 로그인과 원격 저장소를 확인하세요.' }
    $SavedPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $ReleaseResponse = & gh api "repos/$Repository/releases/tags/$Tag" --hostname github.com --include --silent 2>$null
        $ReleaseExit = $LASTEXITCODE
    } finally { $ErrorActionPreference = $SavedPreference }
    if ($ReleaseExit -eq 0) { throw "이미 있는 Release입니다: $Tag" }
    if (($ReleaseResponse -join "`n") -notmatch '(?m)^HTTP/\S+\s+404\b') {
        throw 'Release 존재 여부를 확인하지 못했습니다. 연결과 권한을 확인하세요.'
    }

    $ProjectPath = Join-Path (Get-Location) 'pyproject.toml'
    $ProjectText = [IO.File]::ReadAllText($ProjectPath)
    $ProjectSection = [regex]::Match($ProjectText, '(?ms)^\[project\]\r?\n(?<body>.*?)(?=^\[|\z)')
    $VersionMatch = [regex]::Match($ProjectSection.Groups['body'].Value, '(?m)^version\s*=\s*"(?<version>[^"]+)"')
    if (-not $VersionMatch.Success) { throw 'pyproject.toml의 project.version을 찾을 수 없습니다.' }
    $CurrentVersion = $VersionMatch.Groups['version'].Value
    if ([version]$Version -le [version]$CurrentVersion) { throw '현재 버전보다 큰 새 버전을 지정하세요.' }
    $CommitMessage = "버전 $Version 릴리스 준비"
    $Installer = Join-Path (Get-Location) "dist/installer/MyVideoManager-Setup-$Version.exe"
    $Checksum = "$Installer.sha256"
    $PatchInstaller = Join-Path (Split-Path $Installer) "MyVideoManager-Patch-$Version.exe"
    $Manifest = Join-Path (Split-Path $Installer) "$Version/update-manifest.json"
    $Signature = "$Manifest.sig"
    $AppDirectory = Join-Path (Get-Location) 'dist/my-video-manager'
    $KeyArguments = @()
    if ($PrivateKey) { $KeyArguments = @('--private-key', $PrivateKey) }
    # 암호는 한 번만 받고 preflight/sign 자식 프로세스 환경에만 잠시 제공한다.
    if (-not $DryRun) {
        $KeyInfo = Get-Metadata (@('key-info') + $KeyArguments)
        if ($KeyInfo.encrypted -and -not $SigningPassword) {
            if ([Console]::IsInputRedirected) { throw '비대화형 실행에는 MVM_UPDATE_SIGNING_PASSWORD가 필요합니다.' }
            $SigningPassword = Read-Host 'Signing key password' -AsSecureString
            if ($SigningPassword.Length -eq 0) { throw '서명 키 암호는 비어 있을 수 없습니다.' }
        }
        Get-Metadata (@('preflight') + $KeyArguments) | Out-Null
        foreach ($Output in @($Manifest, $Signature)) {
            if (Test-Path -LiteralPath $Output) { throw "기존 메타데이터를 덮어쓰지 않습니다: $Output" }
        }
    }
    $Previous = Get-Metadata @('previous', '--repository', $Repository, '--version', $Version)
    if ($DisablePatchForPythonBuild -and $Previous.runtime_fingerprint) {
        $Previous.runtime_fingerprint = $null
        $Previous.reason = "$($Previous.reason) (비공식 Python 빌드로 패치 비활성화)"
    }

    # 발행 전 전체 테스트. 아직 아무것도 바꾸지 않았으므로 실패해도 복구할 상태가 없다.
    # -DryRun만 주면 계획 확인이라 건너뛰고, -DryRun -Build 리허설은 실제 발행처럼 실행한다.
    if ($SkipTests) {
        Write-Warning '-SkipTests: 전체 테스트를 건너뜁니다. Windows 전용 테스트는 다른 곳에서 실행되지 않습니다.'
    } elseif ($DryRun -and -not $Build) {
        Write-Host '계획: 실제 발행과 -DryRun -Build에서는 빌드 전에 전체 테스트(scripts/run_tests.ps1)를 실행'
    } else {
        Write-Host '전체 테스트 실행: scripts/run_tests.ps1'
        & "$PSScriptRoot/run_tests.ps1"
        if ($LASTEXITCODE -ne 0) { throw "테스트가 실패했습니다($LASTEXITCODE). 버전·커밋·태그·원격은 바꾸지 않았습니다." }
        if (Get-Git @('status', '--porcelain', '--untracked-files=all')) {
            throw '테스트가 작업 트리를 바꿨습니다. 변경을 정리한 뒤 다시 실행하세요. 버전·커밋·태그·원격은 바꾸지 않았습니다.'
        }
    }

    if ($DryRun) {
        Write-Host "계획: pyproject.toml·uv.lock 버전 $CurrentVersion -> $Version, 커밋: $CommitMessage"
        Write-Host "계획: 태그 $Tag 생성, origin에 main과 태그 push, 설치 파일·SHA-256·매니페스트·서명을 Release 저장소 $Repository에 게시"
        Write-Host '실제 발행 시 서명 키 필요: 앱 내장 공개 키 일치 검사 필수 (DryRun은 개인 키를 읽거나 암호를 묻지 않음).'
        $NotesPreview = Get-Metadata @('notes', '--version', $Version, '--extra-subject', $CommitMessage)
        Write-Host "릴리스 노트 (기준: $($NotesPreview.range)):"
        foreach ($Subject in $NotesPreview.subjects) { Write-Host $Subject }
        if ($Build) {
            & "$PSScriptRoot/build.ps1" -Version $Version
            if ($LASTEXITCODE -ne 0) { throw 'dry-run 빌드에 실패했습니다.' }
        }
        $Plan = Get-PatchPlan
        Show-AssetPlan $Plan
        if ($NotesPreview.include_rename_note) { Write-Host "릴리스 노트 안내: $($NotesPreview.rename_note)" }
        if ($null -eq $Plan.patch_available) { Write-Host "패치 불가 판정 시 릴리스 노트 안내: $($NotesPreview.full_install_note)" }
        elseif (-not $Plan.patch_available) { Write-Host "릴리스 노트 안내: $($NotesPreview.full_install_note)" }
        if ($Build -and $Plan.patch_available) {
            & "$PSScriptRoot/build.ps1" -Version $Version -SkipPyInstaller -PatchOnly
            if ($LASTEXITCODE -ne 0) { throw 'dry-run 패치 빌드에 실패했습니다.' }
        }
        Write-Host '매니페스트·서명·체크섬은 실제 발행 단계에서 생성합니다.'
        Write-Host 'DryRun 완료: 버전·커밋·태그·원격은 변경하지 않았습니다.'
        return
    }

    # 버전 커밋과 태그는 이번 실행이 만든 상태만 복구한다.
    $VersionCommit = $HeadCommit
    $VersionCommitCreated = $false
    $CreatedTag = $null
    $PushAttempted = $false
    $PushConfirmed = $false
    $ProjectUpdated = $false
    $LockUpdated = $false
    $AddAttempted = $false
    $UpdatedProjectBytes = $null
    $UpdatedLockBytes = $null
    $ExpectedProjectOid = $null
    $ExpectedLockOid = $null
    try {
        # 2. project.version과 uv.lock을 함께 갱신하고 한국어로 커밋한다.
        $Offset = $ProjectSection.Groups['body'].Index + $VersionMatch.Groups['version'].Index
        $Updated = $ProjectText.Remove($Offset, $CurrentVersion.Length).Insert($Offset, $Version)
        $UpdatedProjectBytes = (New-Object Text.UTF8Encoding($false)).GetBytes($Updated)
        [IO.File]::WriteAllBytes($ProjectPath, $UpdatedProjectBytes)
        $ProjectUpdated = $true
        $ExpectedProjectOid = Get-BytesBlobOid 'pyproject.toml' $UpdatedProjectBytes
        Invoke-Uv @('lock', '--no-python-downloads', '--python', $Python) | Write-Host
        $UpdatedLockBytes = [IO.File]::ReadAllBytes($LockPath)
        $LockUpdated = $true
        $ExpectedLockOid = Get-BytesBlobOid 'uv.lock' $UpdatedLockBytes
        $AddAttempted = $true
        Get-Git @('add', '--', 'pyproject.toml', 'uv.lock') | Write-Host
        if (-not (Test-Path -LiteralPath $ProjectPath -PathType Leaf) -or
            -not (Test-Path -LiteralPath $LockPath -PathType Leaf) -or
            -not [System.Linq.Enumerable]::SequenceEqual([IO.File]::ReadAllBytes($ProjectPath), $UpdatedProjectBytes) -or
            -not [System.Linq.Enumerable]::SequenceEqual([IO.File]::ReadAllBytes($LockPath), $UpdatedLockBytes) -or
            (Get-IndexBlobOid 'pyproject.toml') -cne $ExpectedProjectOid -or
            (Get-IndexBlobOid 'uv.lock') -cne $ExpectedLockOid) {
            throw '버전 파일 스테이징 중 외부 변경이 감지되어 커밋을 중단합니다.'
        }
        Get-Git @('commit', '-m', $CommitMessage) | Write-Host
        $VersionCommit = Get-Git @('rev-parse', 'HEAD')
        $VersionCommitCreated = ($VersionCommit -ne $HeadCommit)
        # 3. 실패는 아래 catch에서 발행 여부와 로컬 변경을 확인한 뒤 복구한다.
        & "$PSScriptRoot/build.ps1"
        if ($LASTEXITCODE -ne 0) { throw '빌드에 실패했습니다.' }
        if (-not (Test-Path -LiteralPath $Installer -PathType Leaf)) { throw "설치 파일이 없습니다: $Installer" }
        $Plan = Get-PatchPlan
        Show-AssetPlan $Plan
        $Assets = @($Installer, $Checksum, $Manifest, $Signature)
        $ManifestArguments = @('sign', '--version', $Version, '--runtime-fingerprint', (Join-Path $AppDirectory 'runtime-fingerprint.json'), '--full', $Installer, '--output', $Manifest) + $KeyArguments
        if ($Previous.runtime_fingerprint) { $ManifestArguments += @('--previous-fingerprint', $Previous.runtime_fingerprint) }
        if ($Plan.patch_available) {
            & "$PSScriptRoot/build.ps1" -Version $Version -SkipPyInstaller -PatchOnly
            if ($LASTEXITCODE -ne 0) { throw '패치 빌드에 실패했습니다.' }
            $Assets += $PatchInstaller
            $ManifestArguments += @('--patch', $PatchInstaller)
        }
        Get-Metadata $ManifestArguments | Out-Null
        if (Get-Git @('status', '--porcelain', '--untracked-files=all')) { throw '빌드가 추적 대상 파일을 변경했습니다. 발행을 중단합니다.' }
        Get-Metadata @('checksum', '--file', $Installer, '--output', $Checksum) | Out-Null
        # 6. 이전 태그 이후 커밋 제목으로 노트를 만든 뒤 4~5단계에 사용한다.
        $NotesPath = Join-Path (Split-Path $Installer) "release-notes-$Version.md"
        $NotesArguments = @('notes', '--version', $Version, '--output', $NotesPath)
        $NotesArguments += if ($Plan.patch_available) { '--patch-available' } else { '--full-install-only' }
        Get-Metadata $NotesArguments | Out-Null
        # 4. 원격 main이 바뀌면 non-fast-forward/atomic push가 전체를 거부한다. 강제 push하지 않는다.
        Get-Git @('tag', '-a', $Tag, '-m', "버전 $Version 릴리스") | Write-Host
        $CreatedTag = Get-Git @('rev-parse', "refs/tags/$Tag")
        $PushAttempted = $true
        Get-Git @('push', '--atomic', 'origin', 'HEAD:refs/heads/main', "refs/tags/$Tag") | Write-Host
        $PushConfirmed = $true
        # 5. Release 저장소에 태그가 있으면 그 태그로, 없으면 그 저장소 main에 같은 이름의 태그를 만들며 게시한다.
        & gh release create $Tag @Assets --repo "github.com/$Repository" --target main --title "$Tag 릴리스" --notes-file $NotesPath
        if ($LASTEXITCODE -ne 0) { throw 'Release 생성에 실패했습니다. 원격 태그와 자산 상태를 확인하세요. 자동 덮어쓰기는 하지 않습니다.' }
        Write-Host "릴리스 완료: $Tag"

    } catch {
        $Failure = $_
        $RemoteUnchanged = -not $PushAttempted
        if ($PushAttempted -and -not $PushConfirmed) {
            # 응답 유실로 push 성공을 실패로 볼 수도 있으므로 원격을 다시 읽는다.
            try {
                $RemoteRefs = Get-Git @('ls-remote', 'origin', 'refs/heads/main', "refs/tags/$Tag")
                $RemoteUnchanged = $RemoteRefs -match "^$HeadCommit\s+refs/heads/main$"
            } catch { $RemoteUnchanged = $false }
        }
        if ($PushConfirmed -or -not $RemoteUnchanged) {
            Write-Warning "로컬 커밋과 태그를 보존합니다. push 성공 시 원격 main과 $Tag 태그가 남아 있습니다."
            Write-Warning "먼저 확인: git ls-remote origin refs/heads/main refs/tags/$Tag"
            Write-Warning "Release 확인: gh release view $Tag --repo github.com/$Repository"
            Write-Warning "origin의 main/태그가 이번 커밋($VersionCommit)을 가리키고 Release 저장소에 Release가 없으면 실행:"
            $AssetArguments = ($Assets | ForEach-Object { "'" + $_.Replace("'", "''") + "'" }) -join ' '
            Write-Warning "gh release create $Tag $AssetArguments --repo github.com/$Repository --target main --title '$Tag 릴리스' --notes-file '$NotesPath'"
            Write-Warning "Release가 이미 있으면 다음 목록 중 누락 자산만 골라 추가: gh release upload $Tag $AssetArguments --repo github.com/$Repository"
        } else {
            try {
                if ((Get-Git @('rev-parse', 'HEAD')) -ne $VersionCommit) {
                    throw '실행 중 HEAD가 바뀌었습니다.'
                }
                # 커밋 이전 실패는 스크립트가 작성·스테이징한 내용과 일치할 때만 원본으로 복구한다.
                if (-not $VersionCommitCreated) {
                    if ($ProjectUpdated) {
                        Restore-ManagedFile $HeadCommit 'pyproject.toml' $ProjectPath $UpdatedProjectBytes $ExpectedProjectOid $AddAttempted
                    }
                    if ($LockUpdated) {
                        Restore-ManagedFile $HeadCommit 'uv.lock' $LockPath $UpdatedLockBytes $ExpectedLockOid $AddAttempted
                    }
                }
                if (Get-Git @('status', '--porcelain', '--untracked-files=all')) {
                    throw '다른 작업 파일 변경이 있어 자동 복구하지 않습니다.'
                }
                if ($CreatedTag) {
                    # 같은 이름을 외부에서 바꿨으면 삭제하지 않는다.
                    Get-Git @('update-ref', '-d', "refs/tags/$Tag", $CreatedTag) | Write-Host
                }
                if ($VersionCommitCreated) {
                    Get-Git @('reset', '--keep', $HeadCommit) | Write-Host
                    Write-Warning "발행 전 실패: 로컬 버전 커밋과 이번 태그를 복구했습니다 (HEAD=$HeadCommit)."
                } else {
                    Write-Warning "커밋 전 실패: 버전 파일 변경을 복구했습니다 (HEAD=$HeadCommit)."
                }
            } catch {
                Write-Warning "자동 복구 중단: $_"
                Write-Warning 'git status와 git diff를 확인하고 보존할 변경을 먼저 저장하세요.'
                Write-Warning '변경 보관: git stash push --include-untracked'
                if ($CreatedTag) { Write-Warning "이번 태그인지 확인 후 삭제: git update-ref -d refs/tags/$Tag $CreatedTag" }
                Write-Warning "추가 커밋과 현재 브랜치 확인: git log --oneline $HeadCommit..HEAD"
                Write-Warning "현재 HEAD와 작업을 보존한 뒤 이번 버전 커밋($VersionCommit)만 git revert 등으로 정리하세요. 다른 커밋까지 reset하지 마세요."
            }
        }
        throw $Failure
    }
} finally {
    if (-not $DryRun) { Remove-Item Env:MVM_UPDATE_SIGNING_PASSWORD -ErrorAction SilentlyContinue }
    if ($SigningPassword) { $SigningPassword.Dispose() }
    [Console]::OutputEncoding = $OriginalOutputEncoding
}
