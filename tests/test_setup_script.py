"""실제 PowerShell 분기에서 외부 명령만 대체해 전체/빠른 모드 계약을 확인한다."""

import json
from pathlib import Path
import shutil
import subprocess

from wait_helpers import CHILD_READY_TIMEOUT

import pytest


POWERSHELL = shutil.which("powershell")
pytestmark = pytest.mark.skipif(not POWERSHELL, reason="Windows PowerShell 필요")
ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/setup.ps1"
PYTHON_VERSION = (ROOT / ".python-version").read_text(encoding="utf-8").strip()


def run_setup(tmp_path, *, fast=True, missing="", uv_install="present", seven_zip_install="present"):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "frontend").mkdir()
    shutil.copyfile(SCRIPT, tmp_path / "scripts/setup.ps1")
    shutil.copyfile(ROOT / ".python-version", tmp_path / ".python-version")
    harness = tmp_path / "run.ps1"
    harness.write_text(r'''
$ErrorActionPreference = 'Stop'
$global:TestRoot = $PSScriptRoot
$global:Calls = [System.Collections.Generic.List[string]]::new()
$global:UvAvailable = 'UV_INSTALL' -eq 'present'
$global:SevenZipAvailable = 'SEVEN_ZIP_INSTALL' -eq 'present'
function global:Get-Command {
    param([string]$Name, $ErrorAction)
    if ($Name -eq 'uv' -and -not $global:UvAvailable) { return $null }
    if ($Name -eq '7z' -and ('MISSING_TOOL' -eq '7z' -or -not $global:SevenZipAvailable -or 'SEVEN_ZIP_INSTALL' -eq 'file')) { return $null }
    Microsoft.PowerShell.Core\Get-Command $Name -ErrorAction SilentlyContinue
}
function global:Test-Path {
    param([string]$Path)
    if ($Path -like '*7-Zip/7z.exe') { return $global:SevenZipAvailable -and 'MISSING_TOOL' -ne '7z' }
    Microsoft.PowerShell.Management\Test-Path $Path
}
function global:python {
    $global:Calls.Add("python $args")
    $global:LASTEXITCODE = 0
    if ($args -contains 'import sys; print(sys.executable)') { 'python.exe' }
}
function global:node { $global:Calls.Add("node $args"); $global:LASTEXITCODE = 0 }
function global:uv {
    $global:Calls.Add("uv $args")
    if ('UV_INSTALL' -eq 'broken') {
        $global:LASTEXITCODE = 9
        return
    }
    if ($args.Count -ge 2 -and $args[0] -eq 'pip' -and $args[1] -eq 'uninstall') {
        $packages = @()
        for ($i = 2; $i -lt $args.Count; $i++) {
            if ($args[$i] -eq '--python') { $i++; continue }
            $packages += ($args[$i].ToLowerInvariant() -replace '[-_.]+', '-')
        }
        $sitePackages = Join-Path $global:TestRoot '.venv/Lib/site-packages'
        if ([System.IO.Directory]::Exists($sitePackages)) {
            foreach ($dir in @(Get-ChildItem -LiteralPath $sitePackages -Filter '*.dist-info' -Directory)) {
                $name = $null
                $meta = Join-Path $dir.FullName 'METADATA'
                if ([System.IO.File]::Exists($meta)) {
                    foreach ($line in [System.IO.File]::ReadAllLines($meta, [System.Text.Encoding]::UTF8)) {
                        if ($line -eq '') { break }
                        if ($line -imatch '^Name\s*:\s*(.+)$') { $name = $Matches[1].Trim(); break }
                    }
                }
                if (-not $name) {
                    $name = ($dir.Name -replace '-\d.*\.dist-info$', '') -replace '\.dist-info$', ''
                }
                $norm = $name.ToLowerInvariant() -replace '[-_.]+', '-'
                if ($packages -contains $norm) {
                    Remove-Item -LiteralPath $dir.FullName -Recurse -Force -ErrorAction Stop
                }
            }
        }
    }
    $global:LASTEXITCODE = 0
}
function global:npm { $global:Calls.Add("npm $args"); $global:LASTEXITCODE = 0 }
function global:ffmpeg {}
function global:7z {}
function global:winget {
    $global:Calls.Add("winget $args")
    if ($args -contains '7zip.7zip') {
        $global:SevenZipAvailable = 'SEVEN_ZIP_INSTALL' -ne 'missing'
        $global:LASTEXITCODE = 17
        return
    }
    if ($args -notcontains 'astral-sh.uv' -or 'UV_INSTALL' -eq 'present') {
        throw '요청하지 않은 도구 설치'
    }
    $global:UvAvailable = 'UV_INSTALL' -ne 'missing'
    $global:LASTEXITCODE = 17 # 이미 설치됨 등 비영 종료라도 실제 실행 파일로 판정
}
function global:.venv/Scripts/python.exe {
    $global:Calls.Add("venv $args")
    $global:LASTEXITCODE = 0
    if ('MISSING_TOOL' -eq 'ffmpeg' -and "$args" -match 'FFmpegMediaReader') {
        $global:LASTEXITCODE = 1
    }
}
try {
    & "$PSScriptRoot/scripts/setup.ps1" -Worktree:FAST_FLAG
} catch {
    $_.Exception.Message | Set-Content -Encoding UTF8 "$PSScriptRoot/error.txt"
    exit 1
} finally {
    $global:Calls | ConvertTo-Json | Set-Content -Encoding UTF8 "$PSScriptRoot/calls.json"
}
'''.replace("FAST_FLAG", "$true" if fast else "$false")
       .replace("MISSING_TOOL", missing).replace("UV_INSTALL", uv_install)
       .replace("SEVEN_ZIP_INSTALL", seven_zip_install), encoding="utf-8-sig")
    result = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
                            capture_output=True, timeout=CHILD_READY_TIMEOUT)
    calls = json.loads((tmp_path / "calls.json").read_text(encoding="utf-8-sig"))
    error = tmp_path / "error.txt"
    return result, calls, error.read_text(encoding="utf-8-sig") if error.exists() else ""


@pytest.mark.parametrize("fast", [False, True])
def test_setup_keeps_required_steps_and_skips_only_optional_checks(tmp_path, fast):
    result, calls, error = run_setup(tmp_path, fast=fast)
    assert result.returncode == 0, (error, result.stdout, result.stderr)
    assert "uv --version" in calls
    assert f"uv venv --python {PYTHON_VERSION} .venv" in calls
    assert f"uv sync --frozen --inexact --python {PYTHON_VERSION} --link-mode hardlink --extra dev --extra cuda" in calls
    for step in ("npm ci", "npm run build", "venv scripts/generate_web_types.py --check",
                 "venv scripts/install_libmpv.py"):
        assert step in calls
    assert any("QtWebEngineWidgets, QtWebChannel" in call for call in calls)
    assert any("FFmpegMediaReader" in call for call in calls)
    assert any("get_supported_compute_types('cuda')" in call for call in calls)
    for step in ("npm run lint", "npm run typecheck"):
        assert (step in calls) is not fast
    assert any(call.startswith("venv -m pytest") for call in calls) is not fast


def _install_dist(
    tmp_path: Path,
    dist_dir: str,
    *,
    record: str | None = None,
    metadata: str | None = None,
) -> None:
    dist_path = tmp_path / ".venv/Lib/site-packages" / f"{dist_dir}.dist-info"
    dist_path.mkdir(parents=True, exist_ok=True)
    if record is not None:
        (dist_path / "RECORD").write_text(record, encoding="utf-8")
    if metadata is not None:
        (dist_path / "METADATA").write_text(metadata, encoding="utf-8")


@pytest.mark.parametrize(
    "installed,expected_removed",
    [
        (
            [("onnxruntime-1.23.2", "onnxruntime/__init__.py,sha256=abc,10\n", None)],
            ["onnxruntime"],
        ),
        (
            [("onnxruntime_gpu-1.23.2", "onnxruntime/__init__.py,sha256=abc,10\n", None)],
            ["onnxruntime-gpu"],
        ),
        (
            [
                (
                    "onnxruntime_windowsml-1.23.0",
                    "onnxruntime/__init__.py,sha256=abc,10\n",
                    "Metadata-Version: 2.1\nName: onnxruntime-windowsml\n",
                )
            ],
            ["onnxruntime-windowsml"],
        ),
        (
            [
                ("onnxruntime_windowsml-1.23.0", "onnxruntime/__init__.py,sha256=abc,10\n", None),
                ("onnxruntime-1.22.0", "onnxruntime/__init__.py,sha256=abc,10\n", None),
                ("onnxruntime-1.23.2", "onnxruntime/__init__.py,sha256=abc,10\n", None),
                ("onnxruntime_gpu-1.23.2", "onnxruntime/__init__.py,sha256=abc,10\n", None),
                ("onnxruntime_directml-1.23.0", "onnxruntime/__init__.py,sha256=abc,10\n", None),
                ("onnxruntime_extensions-0.13.0", "onnxruntime_extensions/__init__.py,sha256=abc,10\n", None),
            ],
            ["onnxruntime", "onnxruntime-gpu", "onnxruntime-windowsml"],
        ),
        (
            [
                ("onnxruntime_gpu-1.23.2", "onnxruntime/__init__.py,sha256=abc,10\n", None),
                ("onnxruntime_directml-1.23.0", "onnxruntime/__init__.py,sha256=abc,10\n", None),
                ("onnxruntime_extensions-0.13.0", "onnxruntime_extensions/__init__.py,sha256=abc,10\n", None),
            ],
            ["onnxruntime-gpu"],
        ),
        (
            [
                (
                    "onnxruntime_directml-1.23.0",
                    "onnxruntime/__init__.py,sha256=abc,10\n",
                    "Metadata-Version: 2.1\nName: OnnxRuntime_DirectML\n",
                )
            ],
            [],
        ),
        (
            [
                ("onnxruntime_qnn-2.0.0", "onnxruntime_qnn/__init__.py,sha256=abc,10\n", None),
                ("onnxruntime_extensions-0.13.0", "onnxruntime_extensions/__init__.py,sha256=abc,10\n", None),
            ],
            [],
        ),
        (
            [
                ("onnxruntime-1.23.2", None, "Metadata-Version: 2.1\nName: onnxruntime\n"),
                ("onnxruntime_qnn-2.0.0", None, None),
            ],
            [],
        ),
        (
            [
                (
                    "vendor_ort_dir-1.0.0",
                    "onnxruntime/__init__.py,sha256=abc,10\n",
                    "Metadata-Version: 2.1\nName: Vendor_ORT.Custom\nVersion: 1.0.0\n\nName: ignored-body\n",
                )
            ],
            ["vendor-ort-custom"],
        ),
        (
            [
                (
                    "custom_ort.build-0.9.0",
                    "onnxruntime/__init__.py,sha256=abc,10\n",
                    None,
                )
            ],
            ["custom-ort-build"],
        ),
        (
            [
                (
                    "not_conflicting-1.0.0",
                    "my_onnxruntime/__init__.py,sha256=abc,10\n"
                    "nested/onnxruntime/__init__.py,sha256=abc,10\n"
                    "other.py,onnxruntime/__init__.py,10\n",
                    "Metadata-Version: 2.1\nName: not-conflicting\n",
                )
            ],
            [],
        ),
    ],
)
def test_setup_removes_conflicting_onnxruntime_before_syncing(tmp_path, installed, expected_removed):
    for dist_dir, record, metadata in installed:
        _install_dist(tmp_path, dist_dir, record=record, metadata=metadata)
    result, calls, error = run_setup(tmp_path)
    assert result.returncode == 0, (error, result.stdout, result.stderr)
    uninstall_calls = [call for call in calls if call.startswith("uv pip uninstall ")]
    if expected_removed:
        expected = f"uv pip uninstall --python .venv/Scripts/python.exe {' '.join(expected_removed)} onnxruntime-directml"
        assert uninstall_calls == [expected]
        assert calls.index(expected) < next(i for i, call in enumerate(calls) if call.startswith("uv sync "))
    else:
        assert uninstall_calls == []


@pytest.mark.parametrize(
    "record_line",
    [
        r"onnxruntime\__init__.py,sha256=abc,123",
        "ONNXRUNTIME/__INIT__.PY,sha256=abc,123",
        '"onnxruntime/__init__.py",sha256=abc,123',
        "./onnxruntime/__init__.py,sha256=abc,123",
        r'".\onnxruntime\__init__.py",sha256=abc,123',
    ],
)
def test_setup_parses_record_path_variants(tmp_path, record_line):
    _install_dist(
        tmp_path,
        "onnxruntime_windowsml-1.23.0",
        record=f"onnxruntime_windowsml-1.23.0.dist-info/METADATA,sha256=zzz,42\n{record_line}\n",
        metadata="Metadata-Version: 2.1\nName: onnxruntime-windowsml\n",
    )
    result, calls, error = run_setup(tmp_path)
    assert result.returncode == 0, (error, result.stdout, result.stderr)
    uninstall_calls = [call for call in calls if call.startswith("uv pip uninstall ")]
    expected = "uv pip uninstall --python .venv/Scripts/python.exe onnxruntime-windowsml onnxruntime-directml"
    assert uninstall_calls == [expected]
    assert calls.index(expected) < next(i for i, call in enumerate(calls) if call.startswith("uv sync "))


@pytest.mark.parametrize("with_metadata", [True, False])
def test_setup_closes_dist_info_handles_before_uninstalling(tmp_path, with_metadata):
    record = (
        "onnxruntime/__init__.py,sha256=abc,10\n"
        + "".join(f"onnxruntime/extra_{i}.py,sha256=zzz,10\n" for i in range(64))
    )
    metadata = (
        "Metadata-Version: 2.1\nName: onnxruntime\nVersion: 1.23.2\nSummary: test\n\nbody\n"
        if with_metadata
        else None
    )
    _install_dist(tmp_path, "onnxruntime-1.23.2", record=record, metadata=metadata)
    _install_dist(
        tmp_path,
        "onnxruntime_directml-1.23.0",
        record=record,
        metadata="Metadata-Version: 2.1\nName: onnxruntime-directml\nVersion: 1.23.0\n",
    )
    result, calls, error = run_setup(tmp_path)
    assert result.returncode == 0, (error, result.stdout, result.stderr)
    assert not (tmp_path / ".venv/Lib/site-packages/onnxruntime-1.23.2.dist-info").exists()
    assert not (tmp_path / ".venv/Lib/site-packages/onnxruntime_directml-1.23.0.dist-info").exists()


@pytest.mark.parametrize("missing,message", [("7z", "7-Zip이 없습니다"), ("ffmpeg", "FFmpeg/ffprobe 확인에 실패")])
def test_fast_mode_missing_tools_fails_with_full_setup_guidance(tmp_path, missing, message):
    result, calls, error = run_setup(tmp_path, missing=missing)
    assert result.returncode != 0
    assert message in error and "-Worktree 없이" in error
    assert not any(call.startswith("winget ") for call in calls)
    assert not any("get_supported_compute_types" in call for call in calls)
    assert ("venv scripts/install_libmpv.py" in calls) is (missing == "ffmpeg")


@pytest.mark.parametrize("uv_install", ["installed", "missing", "broken"])
def test_uv_install_uses_executable_instead_of_winget_exit_code(tmp_path, uv_install):
    result, calls, error = run_setup(tmp_path, uv_install=uv_install)
    assert sum(call.startswith("winget install --id astral-sh.uv") for call in calls) == 1
    assert (result.returncode == 0) is (uv_install == "installed"), error
    assert ("uv --version" in calls) is (uv_install != "missing")
    if uv_install == "missing":
        assert "uv를 찾을 수 없습니다" in error
    if uv_install == "broken":
        assert "uv check failed" in error
    assert any(call.startswith("uv sync --frozen") for call in calls) is (uv_install == "installed")


@pytest.mark.parametrize("installation", ["command", "file", "missing"])
def test_seven_zip_install_checks_executable_after_nonzero_winget(tmp_path, installation):
    result, calls, error = run_setup(tmp_path, fast=False, seven_zip_install=installation)
    assert sum(call.startswith("winget install --id 7zip.7zip") for call in calls) == 1
    assert (result.returncode == 0) is (installation != "missing"), error
    assert ("venv scripts/install_libmpv.py" in calls) is (installation != "missing")
    if installation == "missing":
        assert "7-Zip을 찾을 수 없습니다" in error
