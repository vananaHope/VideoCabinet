param([switch]$SkipFFmpeg, [switch]$Worktree)
$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..')

function Confirm-Exit([string]$Step) {
    if ($LASTEXITCODE -ne 0) { throw "$Step failed ($LASTEXITCODE)" }
}

python -c "import struct, sys; assert sys.version_info >= (3, 10) and struct.calcsize('P') == 8, '64-bit Python 3.10+ is required'"
Confirm-Exit 'Python check'
if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    throw 'Node.js 22.12 이상이 필요합니다. https://nodejs.org/en/download 에서 설치하고 새 터미널에서 다시 실행하세요 (README 환경 준비 참고).'
}
node -e "const [major, minor] = process.versions.node.split('.').map(Number); process.exit(major < 22 || (major === 22 && minor < 12) ? 1 : 0)"
if ($LASTEXITCODE -ne 0) {
    throw 'Node.js 22.12 이상이 필요합니다. https://nodejs.org/en/download 에서 업데이트하고 새 터미널에서 다시 실행하세요 (README 환경 준비 참고).'
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    # 같은 IDE에서 다른 worktree가 먼저 설치한 경우에도 새 PATH를 찾는다.
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + $env:Path
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    # 2025-09-03 출시. 최초 설치만 고정하고 이미 설치된 uv는 유지한다.
    winget install --id astral-sh.uv --version 0.8.15 --exact --source winget --accept-package-agreements --accept-source-agreements --silent --disable-interactivity
    # 이미 설치됨 등 winget의 비영 종료 코드 대신 실제 uv 실행 파일을 확인한다.
    # winget의 사용자 PATH 변경을 현재 PowerShell에도 반영한다.
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + $env:Path
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        throw 'uv를 찾을 수 없습니다. 새 터미널에서 scripts/setup.ps1을 다시 실행하세요.'
    }
}
uv --version
Confirm-Exit 'uv check'
if (-not (Test-Path '.python-version')) {
    throw '.python-version 파일이 없습니다.'
}
$PinnedPython = (Get-Content -LiteralPath '.python-version' -Raw).Trim()
if (-not (Test-Path '.venv/Scripts/python.exe')) {
    uv venv --python $PinnedPython .venv
    Confirm-Exit 'venv'
}
# onnxruntime/ 폴더를 공유하는 다른 ONNX Runtime 배포판(onnxruntime-directml 제외)이 남아 있으면
# --inexact가 지우지 않으므로 각 dist-info의 RECORD를 확인해 충돌 배포판과 onnxruntime-directml을 함께 지운 뒤
# 아래 sync가 DirectML 빌드만 다시 설치하게 한다(ADR-0011).
$FoundConflictingOnnxRuntime = @()
if (Test-Path '.venv/Lib/site-packages') {
    $ConflictingSet = [System.Collections.Generic.SortedSet[string]]::new([System.StringComparer]::Ordinal)
    foreach ($DistInfo in @(Get-ChildItem -LiteralPath '.venv/Lib/site-packages' -Filter '*.dist-info' -Directory)) {
        $RecordPath = Join-Path $DistInfo.FullName 'RECORD'
        if (-not [System.IO.File]::Exists($RecordPath)) {
            continue
        }
        $HasOnnxRuntimeInit = $false
        foreach ($RecordLine in [System.IO.File]::ReadAllLines($RecordPath, [System.Text.Encoding]::UTF8)) {
            if ([string]::IsNullOrWhiteSpace($RecordLine)) {
                continue
            }
            if ($RecordLine.StartsWith('"')) {
                if ($RecordLine -match '^"((?:[^"]|"")*)"(?:,|$)') {
                    $EntryPath = $Matches[1] -replace '""', '"'
                } else {
                    continue
                }
            } else {
                $CommaIndex = $RecordLine.IndexOf(',')
                $EntryPath = if ($CommaIndex -ge 0) { $RecordLine.Substring(0, $CommaIndex) } else { $RecordLine }
            }
            $NormalizedEntryPath = ($EntryPath -replace '\\', '/') -replace '^(\./)+', ''
            if ($NormalizedEntryPath -ieq 'onnxruntime/__init__.py') {
                $HasOnnxRuntimeInit = $true
                break
            }
        }
        if (-not $HasOnnxRuntimeInit) {
            continue
        }
        $PackageName = $null
        $MetadataPath = Join-Path $DistInfo.FullName 'METADATA'
        if ([System.IO.File]::Exists($MetadataPath)) {
            foreach ($MetaLine in [System.IO.File]::ReadAllLines($MetadataPath, [System.Text.Encoding]::UTF8)) {
                if ($MetaLine -eq '') {
                    break
                }
                if ($MetaLine -imatch '^Name\s*:\s*(.+)$') {
                    $PackageName = $Matches[1].Trim()
                    break
                }
            }
        }
        if (-not $PackageName) {
            $PackageName = ($DistInfo.Name -replace '-\d.*\.dist-info$', '') -replace '\.dist-info$', ''
        }
        $NormalizedName = $PackageName.ToLowerInvariant() -replace '[-_.]+', '-'
        if ($NormalizedName -and $NormalizedName -ne 'onnxruntime-directml') {
            [void]$ConflictingSet.Add($NormalizedName)
        }
    }
    $FoundConflictingOnnxRuntime = @($ConflictingSet)
}
if ($FoundConflictingOnnxRuntime.Count -gt 0) {
    uv pip uninstall --python .venv/Scripts/python.exe @FoundConflictingOnnxRuntime onnxruntime-directml
    Confirm-Exit 'Remove conflicting onnxruntime'
}
# uv는 하드링크 불가 시 경고를 출력하고 복사로 자동 전환한다.
uv sync --frozen --inexact --python $PinnedPython --link-mode hardlink --extra dev --extra cuda
Confirm-Exit 'Python dependencies'
& .venv/Scripts/python.exe -c "from PySide6 import QtWebEngineWidgets, QtWebChannel"
Confirm-Exit 'Qt WebEngine / WebChannel'
& .venv/Scripts/python.exe scripts/generate_web_types.py --check
Confirm-Exit 'Web bridge types'
Push-Location frontend
try {
    npm ci
    Confirm-Exit 'Frontend dependencies'
    if (-not $Worktree) {
        npm run lint
        Confirm-Exit 'Frontend lint'
        npm run typecheck
        Confirm-Exit 'Frontend typecheck'
    }
    npm run build
    Confirm-Exit 'Frontend build'
} finally { Pop-Location }

if (-not $Worktree -and -not $SkipFFmpeg -and -not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    winget install --id Gyan.FFmpeg --version 9.0.2 --exact --source winget --accept-package-agreements --accept-source-agreements --silent --disable-interactivity
    # winget은 이미 동일 버전이 있으면 비영 종료 코드를 반환할 수 있으므로
    # 실제 실행 파일 검증을 아래 어댑터 탐색으로 수행한다.
}
if (-not (Get-Command 7z -ErrorAction SilentlyContinue) -and -not (Test-Path "$env:ProgramFiles/7-Zip/7z.exe")) {
    if ($Worktree) {
        throw '7-Zip이 없습니다. scripts/setup.ps1을 -Worktree 없이 먼저 실행하세요.'
    }
    winget install --id 7zip.7zip --version 26.04 --exact --source winget --accept-package-agreements --accept-source-agreements --silent --disable-interactivity
    # winget 종료 코드보다 설치된 실행 파일을 기준으로 판정한다.
    $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + $env:Path
    if (-not (Get-Command 7z -ErrorAction SilentlyContinue) -and -not (Test-Path "$env:ProgramFiles/7-Zip/7z.exe")) {
        throw '7-Zip을 찾을 수 없습니다. 새 터미널에서 scripts/setup.ps1을 다시 실행하세요.'
    }
}
& .venv/Scripts/python.exe scripts/install_libmpv.py
Confirm-Exit 'libmpv'
& .venv/Scripts/python.exe -c "from my_video_manager.adapters import FFmpegMediaReader; m = FFmpegMediaReader(); print(m.ffmpeg); print(m.ffprobe)"
if ($Worktree -and $LASTEXITCODE -ne 0) {
    throw 'FFmpeg/ffprobe 확인에 실패했습니다. scripts/setup.ps1을 -Worktree 없이 먼저 실행하세요.'
}
Confirm-Exit 'FFmpeg check'
& .venv/Scripts/python.exe -c "from my_video_manager.transcription import prepare_cuda_runtime; prepare_cuda_runtime(); import ctranslate2; print('CUDA GPUs:', ctranslate2.get_cuda_device_count()); print('CUDA compute types:', ctranslate2.get_supported_compute_types('cuda'))"
Confirm-Exit 'CUDA runtime check (NVIDIA GPU and current driver required; see README)'
if (-not $Worktree) {
    & .venv/Scripts/python.exe -m pytest -n auto
    Confirm-Exit 'pytest'
}
Write-Host 'Ready: .venv/Scripts/python.exe -m my_video_manager'
