"""발행 없이 임시 Git 저장소와 가짜 gh/build로 Release의 공개 CLI를 검증한다."""

import os
import hashlib
import importlib
import json
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import tempfile
import sys
import sysconfig

from wait_helpers import CHILD_READY_TIMEOUT

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from my_video_manager.app_version import DISPLAY_NAME, RELEASE_REPOSITORY
from my_video_manager.runtime_fingerprint import NATIVE_FILES, make_runtime_fingerprint
from my_video_manager.update_manifest import verify_manifest


ROOT = Path(__file__).parents[1]
POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")
UV = shutil.which("uv")
pytestmark = pytest.mark.skipif(POWERSHELL is None, reason="PowerShell 필요")

MINIMAL_UV_LOCK = (
    'version = 1\n'
    'revision = 3\n'
    'requires-python = ">=3.10"\n\n'
    '[[package]]\n'
    'name = "test"\n'
    'version = "0.1.0"\n'
    'source = { virtual = "." }\n'
)


def git(repository, *arguments):
    return subprocess.run(["git", "-C", str(repository), *arguments], check=True,
                          capture_output=True, text=True, encoding="utf-8").stdout.strip()


@pytest.fixture(scope="session")
def repository_template():
    """시험마다 복사해 쓸 저장소 쌍. git·uv·키 만들기는 Windows에서 시험당 2~3초라 작업자마다 한 번만 한다."""
    # Git의 receive-pack/PowerShell 5.1은 긴 pytest basetemp에서 MAX_PATH에 걸린다.
    # 이 통합 테스트의 저장소만 짧고 독립적인 OS 임시 경로에 둔다.
    with tempfile.TemporaryDirectory(prefix='mvm-rel-') as temporary:
        yield Path(temporary), *build_repository(Path(temporary))


def build_repository(tmp_path):
    repo = tmp_path / "release repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "릴리스 검사")
    git(repo, "config", "user.email", "release-test@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    git(repo, "config", "core.longpaths", "true")
    git(repo, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    (repo / "scripts").mkdir()
    shutil.copyfile(ROOT / "scripts/release.ps1", repo / "scripts/release.ps1")
    (repo / "pyproject.toml").write_bytes(b'[project]\nname = "test"\nversion = "0.1.0"\n')
    (repo / ".python-version").write_bytes(f"{platform.python_version()}\n".encode("utf-8"))
    (repo / ".gitattributes").write_bytes(b"pyproject.toml text eol=lf\nuv.lock text eol=lf\n.python-version text eol=lf\n")
    (repo / ".gitignore").write_bytes(b"dist/\n.venv/\n")
    python = repo / '.venv/Scripts/python.exe'
    python.parent.mkdir(parents=True)
    # PowerShell 7을 쓰는 Linux에서도 uv가 복사한 인터프리터를 실행할 수 있어야 한다.
    shutil.copy(sys.executable, python)
    shutil.copyfile(Path(sys.prefix) / 'pyvenv.cfg', repo / '.venv/pyvenv.cfg')
    if UV:
        subprocess.run([UV, "lock", "--no-python-downloads", "--python", str(python)],
                       cwd=repo, check=True, capture_output=True, text=True, encoding="utf-8")
    else:
        (repo / "uv.lock").write_bytes(MINIMAL_UV_LOCK.encode("utf-8"))
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(ROOT / 'scripts'))
        public = importlib.import_module('generate_update_key').generate_key(tmp_path / 'keys/test.pem', None)
    runtime = make_runtime_fingerprint(
        dependencies={'cryptography': '50.0.2'},
        python={'implementation': 'CPython', 'version': '3.10.6', 'platform': 'win32', 'machine': 'AMD64'},
        tools={'pyinstaller': '6.16.0', 'pyinstaller-hooks-contrib': '2026.8'},
        native_files={name: hashlib.sha256(name.encode()).hexdigest() for name in NATIVE_FILES},
        hooks={'hook.py': 'b' * 64}, bundle_files=list(NATIVE_FILES))
    synthetic = repo / 'scripts/synthetic-bundle'
    synthetic.mkdir()
    (synthetic / 'runtime-fingerprint.json').write_text(json.dumps(runtime))
    for name in NATIVE_FILES:
        target = synthetic / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(name.encode())
    # The real helper runs behind a fixture transport and an explicit in-process test pin.
    # No product test bypass or real GitHub command is available in this harness.
    (repo / 'scripts/release_metadata.py').write_text('''
import json, os, platform, sys
from pathlib import Path
sys.path.insert(0, os.environ['RELEASE_TEST_SOURCE_SCRIPTS'])
import release_metadata as tool
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from my_video_manager import update_manifest
update_manifest.UPDATE_PUBLIC_KEY = bytes.fromhex(os.environ['RELEASE_TEST_PUBLIC'])
if os.environ.get('RELEASE_TEST_REAL_PYTHON_CHECK') == '1':
    original_py_check = tool.check_python_version
    def check_python_version(path=Path('.python-version'), *, actual=None, sys_version=None, allow_non_ci_build=False):
        return original_py_check(
            path,
            actual=os.environ.get('RELEASE_TEST_PYTHON_ACTUAL') or actual,
            sys_version=os.environ.get('RELEASE_TEST_PYTHON_SYS_VERSION') or sys_version,
            allow_non_ci_build=allow_non_ci_build,
        )
    tool.check_python_version = check_python_version
else:
    tool.EXPECTED_PYTHON_BUILD_SIGNATURES = {platform.python_version(): sys.version.splitlines()[0]}
original = tool.previous_release
def previous_release(repository, version):
    assert repository == os.environ['RELEASE_TEST_RELEASE_REPOSITORY'], repository
    return original(repository, version, api=api)
def api(endpoint, **kwargs):
    kind = os.environ.get('RELEASE_TEST_PREVIOUS', 'first')
    if endpoint.endswith('/latest'):
        assets = [] if kind == 'first' else [{'name': 'update-manifest.json', 'id': 1}]
        if kind not in ('first', 'unsigned'):
            assets.append({'name': 'update-manifest.json.sig', 'id': 2})
        return json.dumps({'tag_name': 'v0.1.0', 'draft': False, 'prerelease': False, 'assets': assets}).encode()
    runtime = json.loads(Path('scripts/synthetic-bundle/runtime-fingerprint.json').read_text())
    fingerprint = runtime['fingerprint'] if kind in ('same', 'unsigned', 'bad-signature') else 'c' * 64
    data = json.dumps({'schema_version': 1, 'version': '0.1.0', 'runtime_fingerprint': fingerprint,
        'previous_runtime_fingerprint': None, 'patch': None, 'patch_available': False,
        'full': {'filename': 'old.exe', 'size': 10, 'sha256': 'a' * 64}}).encode()
    if endpoint.endswith('/2'):
        if kind == 'bad-signature':
            return b'x' * 64
        key = load_pem_private_key(Path(os.environ['RELEASE_TEST_PREVIOUS_KEY']).read_bytes(), password=None)
        return key.sign(data)
    return data
tool.previous_release = previous_release
raise SystemExit(tool.main())
''', encoding='utf-8')
    (repo / "scripts/build.ps1").write_text(r'''param([string]$Version, [switch]$SkipPyInstaller, [switch]$PatchOnly)
if (-not $Version) {
    $Version = [regex]::Match([IO.File]::ReadAllText((Join-Path (Get-Location) 'pyproject.toml')), 'version = "([^"\r\n]+)"').Groups[1].Value
}
if ($env:RELEASE_TEST_DIRTY_BUILD -eq '1') {
    [IO.File]::WriteAllText((Join-Path (Get-Location) 'build-change.txt'), 'preserve me')
}
if ($env:RELEASE_TEST_HEAD_BUILD -eq '1') {
    git commit --allow-empty -m '빌드 중 사용자 작업'
    throw 'HEAD 변경 뒤 빌드 실패'
}
if ($env:RELEASE_TEST_BUILD_FAIL -eq '1') { throw '가짜 빌드 실패' }
if ($env:MVM_UPDATE_SIGNING_PASSWORD) { throw '빌드에 암호가 유출됨' }
New-Item -ItemType Directory -Force dist/installer | Out-Null
if ($PatchOnly) {
    [IO.File]::WriteAllText((Join-Path (Get-Location) "dist/installer/VideoCabinet-Patch-$Version.exe"), "patch $Version")
} else {
    [IO.File]::WriteAllText((Join-Path (Get-Location) "dist/installer/VideoCabinet-Setup-$Version.exe"), $Version)
    Copy-Item -Recurse -Force scripts/synthetic-bundle dist/my-video-manager
}
$global:LASTEXITCODE = 0
''', encoding="utf-8-sig")
    (repo / "scripts/run_tests.ps1").write_text(r'''if ($env:MVM_UPDATE_SIGNING_PASSWORD) { throw '테스트에 암호가 유출됨' }
New-Item -ItemType Directory -Force dist | Out-Null
$Version = [regex]::Match([IO.File]::ReadAllText((Join-Path (Get-Location) 'pyproject.toml')), 'version = "([^"\r\n]+)"').Groups[1].Value
[IO.File]::AppendAllText((Join-Path (Get-Location) 'dist/tests-ran.txt'), "$Version`n")
if ($env:RELEASE_TEST_TESTS_DIRTY -eq '1') { [IO.File]::WriteAllText((Join-Path (Get-Location) 'tests-change.txt'), 'leftover') }
if ($env:RELEASE_TEST_TESTS_FAIL -eq '1') { exit 1 }
exit 0
''', encoding="utf-8-sig")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "첫 구현")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "--bare", str(repo), str(remote)], check=True, capture_output=True)
    git(remote, "config", "core.longpaths", "true")
    url = "https://github.com/release-tests/my-video-manager.git"
    git(repo, "remote", "add", "origin", url)
    # 원격 읽기와 실패 복구 시험의 push 모두 임시 bare 저장소로만 보낸다.
    git(repo, "config", f"url.{remote.as_posix()}.insteadOf", url)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return remote, public


@pytest.fixture
def repository(repository_template, request, monkeypatch):
    template, template_remote, public = repository_template
    temporary = tempfile.TemporaryDirectory(prefix='mvm-rel-')
    request.addfinalizer(temporary.cleanup)
    repo, remote = Path(temporary.name) / "release repo", Path(temporary.name) / "remote.git"
    shutil.copytree(template / "release repo", repo)
    shutil.copytree(template_remote, remote)
    config = repo / ".git/config"
    text = config.read_text(encoding="utf-8")
    assert template_remote.as_posix() in text
    config.write_text(text.replace(template_remote.as_posix(), remote.as_posix()), encoding="utf-8", newline="\n")
    # 키 폴더의 접근 권한(ACL)은 복사되지 않으므로 키는 틀의 것을 함께 쓰고, 키를 바꾼 시험 뒤에는 되돌린다.
    key_path = template / 'keys/test.pem'
    original_key = key_path.read_bytes()
    request.addfinalizer(lambda: key_path.write_bytes(original_key))
    monkeypatch.setenv('PYTHONPATH', os.pathsep.join((str(ROOT / 'src'), sysconfig.get_path('purelib'))))
    monkeypatch.setenv('RELEASE_TEST_SOURCE_SCRIPTS', str(ROOT / 'scripts'))
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    monkeypatch.setenv('RELEASE_TEST_KEY', str(key_path))
    monkeypatch.setenv('RELEASE_TEST_PUBLIC', public.hex())
    return repo, remote


def run_release(repository, *, build=False, status="404", build_fail=False, dry_run=True, dirty_build=False,
                head_build=False, redirect=False, previous='first', key_state='matching', publish=False,
                version='0.2.0', skip_tests=False, tests_fail=False, tests_dirty=False, uv_fail=False,
                uv_fail_mode='', uv_fail_stage=False, external_lock_edit=False, git_hook_action='',
                git_log_path=None, utf8_bom_input=False, stub_uv=None, allow_different_python_build=False,
                real_python_check=False, python_actual=None, python_sys_version=None, extra_path_entries=None):
    repo, _ = repository
    use_stub_uv = (UV is None) if stub_uv is None else bool(stub_uv)
    env = {**os.environ, "RELEASE_TEST_SCRIPT": str(repo / "scripts/release.ps1"),
           "RELEASE_TEST_STATUS": status, "RELEASE_TEST_BUILD": str(int(build)),
           "RELEASE_TEST_BUILD_FAIL": str(int(build_fail)),
           "RELEASE_TEST_DRY_RUN": str(int(dry_run)),
           "RELEASE_TEST_DIRTY_BUILD": str(int(dirty_build)),
           "RELEASE_TEST_HEAD_BUILD": str(int(head_build)), "RELEASE_TEST_REDIRECT": str(int(redirect)),
           'RELEASE_TEST_PREVIOUS': previous, 'RELEASE_TEST_PUBLISH': str(int(publish)),
           'RELEASE_TEST_VERSION': version, 'RELEASE_TEST_RELEASE_REPOSITORY': RELEASE_REPOSITORY,
           'RELEASE_TEST_SKIP_TESTS': str(int(skip_tests)), 'RELEASE_TEST_TESTS_FAIL': str(int(tests_fail)),
           'RELEASE_TEST_TESTS_DIRTY': str(int(tests_dirty)), 'RELEASE_TEST_UV_FAIL': str(int(uv_fail)),
           'RELEASE_TEST_UV_FAIL_MODE': uv_fail_mode,
           'RELEASE_TEST_UV_FAIL_STAGE': str(int(uv_fail_stage)),
           'RELEASE_TEST_EXTERNAL_LOCK_EDIT': str(int(external_lock_edit)),
           'RELEASE_TEST_GIT_HOOK': git_hook_action,
           'RELEASE_TEST_GIT_LOG': str(git_log_path) if git_log_path else '',
           'RELEASE_TEST_UTF8_BOM_INPUT': str(int(utf8_bom_input)),
           'RELEASE_TEST_STUB_UV': str(int(use_stub_uv)),
           'RELEASE_TEST_ALLOW_DIFF_PYTHON': str(int(allow_different_python_build)),
           'RELEASE_TEST_REAL_PYTHON_CHECK': str(int(real_python_check)),
           'RELEASE_TEST_REAL_GIT': shutil.which('git') or ''}
    if python_actual is not None:
        env['RELEASE_TEST_PYTHON_ACTUAL'] = python_actual
    if python_sys_version is not None:
        env['RELEASE_TEST_PYTHON_SYS_VERSION'] = python_sys_version
    if extra_path_entries:
        env['PATH'] = os.pathsep.join([*map(str, extra_path_entries), env.get('PATH', '')])
    env['RELEASE_TEST_PREVIOUS_KEY'] = env['RELEASE_TEST_KEY']
    if key_state == 'missing':
        env['RELEASE_TEST_KEY'] += '.missing'
    elif key_state == 'placeholder':
        env['RELEASE_TEST_PUBLIC'] = ''
    elif key_state == 'mismatch':
        env['RELEASE_TEST_PUBLIC'] = Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex()
    # Python을 거쳐 상속된 PowerShell 7 모듈 경로로 5.1 기본 모듈이 가려지지 않게 한다.
    env = {key: value for key, value in env.items() if key.lower() != "psmodulepath"}
    # 함수가 실제 gh를 가린다. 발행 명령이 오면 즉시 실패하며 네트워크는 사용하지 않는다.
    harness = '''
$ErrorActionPreference = 'Stop'
# 한국어 Windows PowerShell 5.1 기본 콘솔을 재현한다. UTF-8 보정은 제품 책임이다.
[Console]::OutputEncoding = [Text.Encoding]::GetEncoding(949)
$SavedHarnessInputEncoding = $null
if ($env:RELEASE_TEST_UTF8_BOM_INPUT -eq '1') {
    $SavedHarnessInputEncoding = [Console]::InputEncoding
    [Console]::InputEncoding = [Text.Encoding]::GetEncoding(65001)
}
function global:gh {
    if ($env:MVM_UPDATE_SIGNING_PASSWORD -and $env:RELEASE_TEST_DRY_RUN -ne '1') { throw 'gh에 암호가 유출됨' }
    if ($args[0] -eq 'release' -and $args[1] -eq 'create') {
        [IO.File]::WriteAllText((Join-Path (Get-Location) 'dist/upload-arguments.json'), (ConvertTo-Json @($args)))
        if ($env:RELEASE_TEST_PUBLISH -eq '1') { $global:LASTEXITCODE = 0; return }
        throw '가짜 Release 실패'
    }
    if ($args[0] -ne 'api') { throw '금지된 gh 명령' }
    # Release 조회는 -ReleaseRepository 기본값으로만 가고 git 원격 origin은 쓰지 않는다.
    if ($args[1] -notmatch "^repos/$([regex]::Escape($env:RELEASE_TEST_RELEASE_REPOSITORY))(/|$)") { throw 'Release 저장소가 아닌 저장소' }
    if ($args[1] -notmatch '/releases/') {
        $global:LASTEXITCODE = 0
        return
    }
    if ($env:RELEASE_TEST_STATUS -eq '200') {
        Write-Output 'HTTP/2.0 200 OK'
        $global:LASTEXITCODE = 0
    } else {
        Write-Output "HTTP/2.0 $env:RELEASE_TEST_STATUS Error"
        $global:LASTEXITCODE = 1
    }
}
$RealGit = if ($env:RELEASE_TEST_REAL_GIT) { $env:RELEASE_TEST_REAL_GIT } else { (Get-Command git -CommandType Application | Select-Object -First 1).Source }
$Utf8NoBom = New-Object Text.UTF8Encoding($false)
if ($env:RELEASE_TEST_UV_FAIL -eq '1') {
    function global:uv {
        if ($args[0] -eq 'lock') {
            $StagedFiles = @()
            if ($env:RELEASE_TEST_UV_FAIL_MODE -eq 'uv-lock-only') {
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'uv.lock'), "`n# external-lock-edit`n", $Utf8NoBom)
                $StagedFiles = @('uv.lock')
            } elseif ($env:RELEASE_TEST_UV_FAIL_MODE -eq 'pyproject-only') {
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'pyproject.toml'), "`n# external-pyproject-edit`n", $Utf8NoBom)
                $StagedFiles = @('pyproject.toml')
            } elseif ($env:RELEASE_TEST_UV_FAIL_MODE -eq 'both') {
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'pyproject.toml'), "`n# external-pyproject-edit`n", $Utf8NoBom)
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'uv.lock'), "`n# external-lock-edit`n", $Utf8NoBom)
                $StagedFiles = @('pyproject.toml', 'uv.lock')
            }
            if ($env:RELEASE_TEST_UV_FAIL_STAGE -eq '1' -and $StagedFiles.Count -gt 0) {
                & $RealGit add -- @StagedFiles | Out-Null
            }
            $global:LASTEXITCODE = 1
            return
        }
        $global:LASTEXITCODE = 0
    }
} elseif ($env:RELEASE_TEST_STUB_UV -eq '1') {
    function global:uv {
        if ($args[0] -eq 'lock') {
            $Ver = [regex]::Match([IO.File]::ReadAllText((Join-Path (Get-Location) 'pyproject.toml')), 'version = "([^"\r\n]+)"').Groups[1].Value
            $LockFile = Join-Path (Get-Location) 'uv.lock'
            $Text = [IO.File]::ReadAllText($LockFile)
            $UpdatedLock = ([regex]'version = "[^"\r\n]+"').Replace($Text, "version = `"$Ver`"", 1)
            [IO.File]::WriteAllText($LockFile, $UpdatedLock, $Utf8NoBom)
        }
        $global:LASTEXITCODE = 0
    }
}
if ($env:RELEASE_TEST_EXTERNAL_LOCK_EDIT -eq '1' -or $env:RELEASE_TEST_GIT_HOOK -or $env:RELEASE_TEST_GIT_LOG) {
    function global:git {
        if ($env:RELEASE_TEST_GIT_LOG) {
            [IO.File]::AppendAllText($env:RELEASE_TEST_GIT_LOG, (($args -join ' ') + "`n"), $Utf8NoBom)
        }
        $Hook = $env:RELEASE_TEST_GIT_HOOK
        if ($args[0] -eq 'add') {
            if ($Hook -eq 'before-add-pyproject') {
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'pyproject.toml'), "`n# external-pre-add-pyproject`n", $Utf8NoBom)
                & $RealGit @args
                return
            }
            if ($Hook -eq 'before-add-lock') {
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'uv.lock'), "`n# external-pre-add-lock`n", $Utf8NoBom)
                & $RealGit @args
                return
            }
            if ($Hook -eq 'after-add-pyproject') {
                & $RealGit @args
                $AddExit = $LASTEXITCODE
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'pyproject.toml'), "`n# external-post-add-pyproject`n", $Utf8NoBom)
                $global:LASTEXITCODE = $AddExit
                return
            }
            if ($Hook -eq 'after-add-lock') {
                & $RealGit @args
                $AddExit = $LASTEXITCODE
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'uv.lock'), "`n# external-post-add-lock`n", $Utf8NoBom)
                $global:LASTEXITCODE = $AddExit
                return
            }
        }
        if ($args[0] -eq 'commit') {
            if ($env:RELEASE_TEST_EXTERNAL_LOCK_EDIT -eq '1') {
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'uv.lock'), "`n# external-user-edit`n", $Utf8NoBom)
                $global:LASTEXITCODE = 1
                return
            }
            if ($Hook -eq 'commit-fail-edit-pyproject') {
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'pyproject.toml'), "`n# external-commit-pyproject`n", $Utf8NoBom)
                $global:LASTEXITCODE = 1
                return
            }
            if ($Hook -eq 'commit-fail-edit-lock') {
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'uv.lock'), "`n# external-commit-lock`n", $Utf8NoBom)
                $global:LASTEXITCODE = 1
                return
            }
            if ($Hook -eq 'commit-fail-edit-both') {
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'pyproject.toml'), "`n# external-commit-pyproject`n", $Utf8NoBom)
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'uv.lock'), "`n# external-commit-lock`n", $Utf8NoBom)
                $global:LASTEXITCODE = 1
                return
            }
            if ($Hook -eq 'commit-fail-stage-pyproject') {
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'pyproject.toml'), "`n# external-staged-pyproject`n", $Utf8NoBom)
                & $RealGit add -- pyproject.toml | Out-Null
                $global:LASTEXITCODE = 1
                return
            }
            if ($Hook -eq 'commit-fail-stage-lock') {
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'uv.lock'), "`n# external-staged-lock`n", $Utf8NoBom)
                & $RealGit add -- uv.lock | Out-Null
                $global:LASTEXITCODE = 1
                return
            }
            if ($Hook -eq 'commit-fail-stage-both') {
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'pyproject.toml'), "`n# external-staged-pyproject`n", $Utf8NoBom)
                [IO.File]::AppendAllText((Join-Path (Get-Location) 'uv.lock'), "`n# external-staged-lock`n", $Utf8NoBom)
                & $RealGit add -- pyproject.toml uv.lock | Out-Null
                $global:LASTEXITCODE = 1
                return
            }
        }
        & $RealGit @args
    }
}
try {
    $CommonParams = @{
        Version = $env:RELEASE_TEST_VERSION
        PrivateKey = $env:RELEASE_TEST_KEY
        DryRun = ($env:RELEASE_TEST_DRY_RUN -eq '1')
        Build = ($env:RELEASE_TEST_BUILD -eq '1')
        SkipTests = ($env:RELEASE_TEST_SKIP_TESTS -eq '1')
        AllowDifferentPythonBuild = ($env:RELEASE_TEST_ALLOW_DIFF_PYTHON -eq '1')
    }
    if ($env:RELEASE_TEST_REDIRECT -eq '1') {
        & $env:RELEASE_TEST_SCRIPT @CommonParams *>&1 | ForEach-Object { Write-Output $_ }
    } else {
        & $env:RELEASE_TEST_SCRIPT @CommonParams
    }
    $ResultCode = 0
} catch { Write-Output $_; $ResultCode = 1 } finally {
    if ($null -ne $SavedHarnessInputEncoding) { [Console]::InputEncoding = $SavedHarnessInputEncoding }
}
Write-Output "RESTORED_ENCODING=$([Console]::OutputEncoding.CodePage)"
Write-Output "POWERSHELL_MAJOR=$($PSVersionTable.PSVersion.Major)"
Write-Output "PASSWORD_ENV_CLEARED=$(-not (Test-Path Env:MVM_UPDATE_SIGNING_PASSWORD))"
exit $ResultCode
'''
    return subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", harness],
                          env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=CHILD_READY_TIMEOUT)


def snapshot(repository):
    repo, remote = repository
    return (git(repo, "rev-parse", "HEAD"), git(repo, "show-ref"),
            (repo / "pyproject.toml").read_bytes(), (repo / "uv.lock").read_bytes(),
            git(remote, "show-ref"))


def test_release_repository_default_matches_app_constant():
    script = (ROOT / 'scripts/release.ps1').read_text(encoding='utf-8-sig')
    assert f"[string]$ReleaseRepository = '{RELEASE_REPOSITORY}'" in script
    assert RELEASE_REPOSITORY == 'vananaHope/VideoCabinet'


@pytest.mark.parametrize("build", [False, True])
def test_dry_run_does_not_change_version_commits_refs_or_remote(repository, build):
    before = snapshot(repository)
    result = run_release(repository, build=build)
    assert result.returncode == 0, result.stdout + result.stderr
    assert snapshot(repository) == before
    repo, _ = repository
    assert git(repo, "status", "--porcelain") == ""
    assert "첫 구현" in result.stdout
    assert "RESTORED_ENCODING=949" in result.stdout
    if os.name == "nt":
        assert "POWERSHELL_MAJOR=5" in result.stdout
    assert "0.1.0 -> 0.2.0" in result.stdout
    installer = repo / "dist/installer/VideoCabinet-Setup-0.2.0.exe"
    assert installer.exists() == build
    if build:
        assert installer.read_text() == "0.2.0"


@pytest.mark.parametrize("state", ["dirty", "untracked", "ahead", "behind", "remote_advanced", "branch", "local_tag", "remote_tag"])
def test_preflight_rejects_unsafe_repository_without_mutating_it(repository, state):
    repo, remote = repository
    initial = git(repo, "rev-parse", "HEAD")
    if state == "dirty":
        (repo / "pyproject.toml").write_text('changed', encoding="utf-8")
    elif state == "untracked":
        (repo / "untracked.txt").touch()
    elif state == "branch":
        git(repo, "checkout", "-b", "feature")
    elif state == "local_tag":
        git(repo, "update-ref", "refs/tags/v0.2.0", initial)
    elif state == "remote_tag":
        git(remote, "update-ref", "refs/tags/v0.2.0", initial)
    else:
        git(repo, "commit", "--allow-empty", "-m", "다음 변경")
        advanced = git(repo, "rev-parse", "HEAD")
        if state in ("behind", "remote_advanced"):
            # 로컬 객체를 공유하는 임시 bare 저장소를 다시 만들어 push 없이 원격 전진을 흉내 낸다.
            git(remote, "fetch", str(repo), "main")
            git(remote, "update-ref", "refs/heads/main", advanced)
            git(repo, "reset", "--hard", initial)
            if state == "behind":
                git(repo, "update-ref", "refs/remotes/origin/main", advanced)
    before = snapshot(repository)
    result = run_release(repository)
    assert result.returncode != 0, result.stdout
    assert snapshot(repository) == before
    assert not (repo / "dist").exists()


@pytest.mark.parametrize("status", ["200", "403", "500"])
def test_existing_release_or_inconclusive_lookup_stops(repository, status):
    before = snapshot(repository)
    result = run_release(repository, status=status)
    assert result.returncode != 0
    assert snapshot(repository) == before
    assert git(repository[0], "status", "--porcelain") == ""


def test_dry_run_build_failure_does_not_commit_or_publish(repository):
    before = snapshot(repository)
    result = run_release(repository, build=True, build_fail=True)
    assert result.returncode != 0
    assert snapshot(repository) == before
    assert git(repository[0], "status", "--porcelain") == ""


def test_notes_start_after_previous_version_tag(repository):
    repo, remote = repository
    git(repo, "update-ref", "refs/tags/v0.1.0", "HEAD")
    git(repo, "commit", "--allow-empty", "-m", "후속 수정")
    advanced = git(repo, "rev-parse", "HEAD")
    git(remote, "fetch", str(repo), "main")
    git(remote, "update-ref", "refs/heads/main", advanced)
    git(repo, "update-ref", "refs/remotes/origin/main", advanced)
    before = snapshot(repository)
    result = run_release(repository)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "후속 수정" in result.stdout
    assert "첫 구현" not in result.stdout
    assert snapshot(repository) == before


def reject_push(remote):
    hooks = remote / "hooks"
    git(remote, "config", "core.hooksPath", hooks.as_posix())
    hook = hooks / "pre-receive"
    hook.write_text("#!/bin/sh\necho TEST_PUSH_REJECTED >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)


def test_build_throw_restores_local_version_commit(repository):
    before = snapshot(repository)
    result = run_release(repository, dry_run=False, build_fail=True)
    assert result.returncode != 0
    assert snapshot(repository) == before
    assert git(repository[0], "status", "--porcelain") == ""
    assert "로컬 버전 커밋과 이번 태그를 복구했습니다" in result.stdout
    assert "RESTORED_ENCODING=949" in result.stdout


def test_rejected_push_restores_commit_tag_and_preserves_korean_notes(repository):
    repo, remote = repository
    reject_push(remote)
    before = snapshot(repository)
    result = run_release(repository, dry_run=False)
    assert result.returncode != 0
    assert "TEST_PUSH_REJECTED" in result.stderr + result.stdout
    assert snapshot(repository) == before
    assert git(repo, "status", "--porcelain") == ""
    notes = repo / "dist/installer/release-notes-0.2.0.md"
    assert notes.read_text(encoding="utf-8").endswith("- 첫 구현\n- 버전 0.2.0 릴리스 준비")
    assert '전체 설치 파일로 한 번 설치해야' in notes.read_text(encoding='utf-8')
    assert "RESTORED_ENCODING=949" in result.stdout
    if os.name == "nt":
        assert "POWERSHELL_MAJOR=5" in result.stdout


def test_build_changes_are_preserved_with_exact_recovery_commands(repository):
    repo, remote = repository
    before = snapshot(repository)
    result = run_release(repository, dry_run=False, dirty_build=True)
    assert result.returncode != 0
    assert (repo / "build-change.txt").read_text() == "preserve me"
    assert git(repo, "rev-parse", "HEAD") != before[0]
    assert git(remote, "show-ref") == before[4]
    assert "git stash push --include-untracked" in result.stdout
    assert f"git log --oneline {before[0]}..HEAD" in result.stdout
    assert 'git revert' in result.stdout
    assert f"git reset --keep {before[0]}" not in result.stdout


def test_release_failure_preserves_pushed_refs_and_prints_manual_completion(repository):
    repo, remote = repository
    result = run_release(repository, dry_run=False)
    assert result.returncode != 0
    head = git(repo, "rev-parse", "HEAD")
    assert git(remote, "rev-parse", "main") == head
    assert git(remote, "rev-parse", "v0.2.0^{}") == head
    assert git(repo, "rev-parse", "v0.2.0^{}") == head
    assert "git ls-remote origin refs/heads/main refs/tags/v0.2.0" in result.stdout
    assert f"gh release view v0.2.0 --repo github.com/{RELEASE_REPOSITORY}" in result.stdout
    # 경고는 콘솔 폭에서 줄바꿈될 수 있어 공백을 합친 뒤 비교한다.
    create = " ".join(result.stdout.split("gh release create v0.2.0", 1)[1].split("--notes-file", 1)[0].split())
    assert f"--repo github.com/{RELEASE_REPOSITORY} --target main" in create
    assert "--verify-tag" not in result.stdout
    assert "--notes-file" in result.stdout
    assert "gh release upload v0.2.0" in result.stdout
    assert git(repo, "status", "--porcelain") == ""


def test_head_change_preserves_user_commit_and_never_suggests_reset(repository):
    repo, remote = repository
    before = snapshot(repository)
    result = run_release(repository, dry_run=False, head_build=True)
    assert result.returncode != 0
    assert git(repo, 'log', '-1', '--format=%s') == '빌드 중 사용자 작업'
    assert git(repo, 'rev-list', '--count', f'{before[0]}..HEAD') == '2'
    assert git(remote, 'show-ref') == before[4]
    assert 'git revert' in result.stdout
    assert 'git reset --keep' not in result.stdout


def test_redirected_git_stderr_warning_does_not_leave_index_lock(repository):
    repo, _ = repository
    git(repo, 'config', 'core.autocrlf', 'true')
    before = snapshot(repository)
    result = run_release(repository, dry_run=False, build_fail=True, redirect=True)
    assert result.returncode != 0
    assert snapshot(repository) == before
    assert not (repo / '.git/index.lock').exists()


@pytest.mark.parametrize('previous', ['first', 'same', 'changed', 'unsigned', 'bad-signature'])
@pytest.mark.parametrize('build', [False, True])
def test_dry_run_asset_plan_and_conditional_patch(repository, previous, build):
    repo, _ = repository
    if not build:
        shutil.copytree(repo / 'scripts/synthetic-bundle', repo / 'dist/my-video-manager')
    before = snapshot(repository)
    result = run_release(repository, previous=previous, build=build, key_state='missing')
    assert result.returncode == 0, result.stdout + result.stderr
    assert snapshot(repository) == before
    assert '패치 가능: ' + ('True' if previous == 'same' else 'False') in result.stdout
    assert '실제 발행 시 서명 키 필요' in result.stdout
    for name in ('VideoCabinet-Setup-0.2.0.exe', 'update-manifest.json', 'update-manifest.json.sig'):
        assert name in result.stdout
    fingerprint = json.loads((repo / 'scripts/synthetic-bundle/runtime-fingerprint.json').read_text())['fingerprint']
    assert f'새 지문: {fingerprint}' in result.stdout
    if previous == 'same':
        assert f'이전 지문: {fingerprint}' in result.stdout
        assert '패치 생성·업로드 제외' not in result.stdout
    else:
        assert '패치 생성·업로드 제외' in result.stdout
        assert '전체 설치 파일로 한 번 설치해야' in result.stdout
    assert (repo / 'dist/installer/VideoCabinet-Patch-0.2.0.exe').exists() == (build and previous == 'same')
    assert not (repo / 'dist/installer/0.2.0/update-manifest.json').exists()
    assert not (repo / 'dist/upload-arguments.json').exists()


@pytest.mark.parametrize('state,reason', [
    ('missing', 'No such file'), ('placeholder', '앱 공개 키가 설정되지'), ('mismatch', '서명 키가 앱 공개 키와 다릅니다'),
])
def test_invalid_signing_key_stops_before_commit_build_or_publish(repository, state, reason):
    before = snapshot(repository)
    result = run_release(repository, dry_run=False, key_state=state)
    assert result.returncode != 0
    assert reason in result.stdout + result.stderr
    assert snapshot(repository) == before
    assert not (repository[0] / 'dist').exists()


@pytest.mark.parametrize('previous', ['first', 'same', 'changed', 'unsigned', 'bad-signature'])
def test_publication_uploads_only_eligible_assets_with_verified_manifest(repository, previous):
    repo, _ = repository
    # A leftover patch must never be picked up by a glob on a changed runtime release.
    installer = repo / 'dist/installer'
    installer.mkdir(parents=True)
    patch = installer / 'VideoCabinet-Patch-0.2.0.exe'
    patch.write_bytes(b'stale patch')
    result = run_release(repository, dry_run=False, previous=previous, publish=True)
    assert result.returncode == 0, result.stdout + result.stderr
    output = installer / '0.2.0/update-manifest.json'
    manifest = verify_manifest(output.read_bytes(), output.with_suffix('.json.sig').read_bytes(),
                               public_key=bytes.fromhex(os.environ['RELEASE_TEST_PUBLIC']))
    assert manifest.version == '0.2.0'
    assert manifest.patch_available == (previous == 'same')
    assert (manifest.patch is not None) == (previous == 'same')
    if previous in ('unsigned', 'bad-signature'):
        assert manifest.previous_runtime_fingerprint is None
        assert ('서명 없음' if previous == 'unsigned' else '검증 실패') in result.stdout
    arguments = json.loads((repo / 'dist/upload-arguments.json').read_text(encoding='utf-8-sig'))
    assets = {Path(arg).name for arg in arguments[3:arguments.index('--repo')]}
    expected = {'VideoCabinet-Setup-0.2.0.exe', 'VideoCabinet-Setup-0.2.0.exe.sha256',
                'update-manifest.json', 'update-manifest.json.sig'}
    if previous == 'same':
        expected.add(patch.name)
    else:
        assert patch.read_bytes() == b'stale patch'
    assert assets == expected
    # origin에는 커밋과 태그를 push하고, Release는 -ReleaseRepository 저장소에 만든다.
    _, remote = repository
    head = git(repo, 'rev-parse', 'HEAD')
    assert git(remote, 'rev-parse', 'main') == head
    assert git(remote, 'rev-parse', 'v0.2.0^{}') == head
    options = arguments[arguments.index('--repo'):]
    assert options[:4] == ['--repo', f'github.com/{RELEASE_REPOSITORY}', '--target', 'main']
    assert '--verify-tag' not in arguments
    committed = set(git(repo, 'show', '--name-only', '--format=', 'HEAD').splitlines())
    assert committed == {'pyproject.toml', 'uv.lock'}
    assert 'version = "0.2.0"' in (repo / 'uv.lock').read_text(encoding='utf-8')
    if UV:
        lock_check = subprocess.run(
            [UV, 'lock', '--check', '--no-python-downloads', '--python', str(repo / '.venv/Scripts/python.exe')],
            cwd=repo, capture_output=True, text=True, encoding='utf-8',
        )
        assert lock_check.returncode == 0, lock_check.stdout + lock_check.stderr


def test_uv_lock_failure_before_commit_restores_pyproject_and_uv_lock(repository, tmp_path):
    repo, _ = repository
    before = snapshot(repository)
    git_log = tmp_path / 'git-calls.log'
    result = run_release(
        repository, dry_run=False, uv_fail=True, uv_fail_mode='clean',
        git_log_path=git_log,
    )
    assert result.returncode != 0
    assert 'uv lock' in result.stdout + result.stderr
    assert snapshot(repository) == before
    assert git(repo, 'status', '--porcelain') == ''
    recorded_calls = git_log.read_text(encoding='utf-8').splitlines()
    assert recorded_calls
    assert not any('reset --keep' in call for call in recorded_calls), recorded_calls
    assert not any(call.startswith('reset ') or call == 'reset' for call in recorded_calls), recorded_calls
    if UV:
        lock_check = subprocess.run(
            [UV, 'lock', '--check', '--no-python-downloads', '--python', str(repo / '.venv/Scripts/python.exe')],
            cwd=repo, capture_output=True, text=True, encoding='utf-8',
        )
        assert lock_check.returncode == 0, lock_check.stdout + lock_check.stderr


@pytest.mark.parametrize('edit_mode', ['uv-lock-only', 'both'])
def test_uv_lock_failure_preserves_external_edits(repository, edit_mode):
    repo, remote = repository
    before = snapshot(repository)
    result = run_release(repository, dry_run=False, uv_fail=True, uv_fail_mode=edit_mode)
    assert result.returncode != 0
    assert git(repo, 'rev-parse', 'HEAD') == before[0]
    assert git(remote, 'show-ref') == before[4]
    assert '# external-lock-edit' in (repo / 'uv.lock').read_text(encoding='utf-8')
    status_lines = subprocess.run(
        ['git', '-C', str(repo), 'status', '--porcelain'],
        check=True, capture_output=True, text=True, encoding='utf-8',
    ).stdout.splitlines()
    assert ' M uv.lock' in status_lines
    assert 'MM uv.lock' not in status_lines
    if edit_mode == 'both':
        assert '# external-pyproject-edit' in (repo / 'pyproject.toml').read_text(encoding='utf-8')
        assert ' M pyproject.toml' in status_lines
    else:
        assert (repo / 'pyproject.toml').read_bytes() == before[2]
    assert '다른 작업 파일 변경이 있어 자동 복구하지 않습니다' in result.stdout


def write_git_wrapper(directory, real_git, hook=None):
    """테스트 저장소 전용 git. hash-object 직전에만 외부 편집을 재현하고 표준 입력은 git에 남긴다."""
    if os.name == 'nt':
        command = (f'if "%~1"=="hash-object" "{sys.executable}" "{hook}" %* < NUL\n' if hook else '')
        (directory / 'git.cmd').write_text(
            f'@echo off\n{command}"{real_git}" %*\n', encoding='ascii', newline='\r\n')
    else:
        command = (f'if [ "$1" = hash-object ]; then {shlex.join([sys.executable, str(hook)])} "$@" </dev/null; fi\n'
                   if hook else '')
        wrapper = directory / 'git'
        wrapper.write_text(f'#!/bin/sh\n{command}exec {shlex.quote(real_git)} "$@"\n', encoding='utf-8')
        wrapper.chmod(0o755)


def test_precommit_external_uv_lock_edit_is_preserved_not_overwritten(repository, tmp_path):
    repo, remote = repository
    before = snapshot(repository)
    # PATH에 git 실행 파일이 복수로 존재할 때도 단일 실행 파일만 사용해 정상 동작하는지 함께 검증한다.
    real_git = shutil.which('git')
    dup_dir = tmp_path / 'dup-git'
    dup_dir.mkdir()
    if real_git:
        write_git_wrapper(dup_dir, real_git)
    result = run_release(
        repository, dry_run=False, external_lock_edit=True,
        extra_path_entries=[dup_dir] if real_git else None,
    )
    assert result.returncode != 0
    assert git(repo, 'rev-parse', 'HEAD') == before[0]
    assert git(remote, 'show-ref') == before[4]
    assert '# external-user-edit' in (repo / 'uv.lock').read_text(encoding='utf-8')
    status_lines = subprocess.run(
        ['git', '-C', str(repo), 'status', '--porcelain'],
        check=True, capture_output=True, text=True, encoding='utf-8',
    ).stdout.splitlines()
    assert ' M uv.lock' in status_lines
    assert 'MM uv.lock' not in status_lines
    assert '다른 작업 파일 변경이 있어 자동 복구하지 않습니다' in result.stdout


@pytest.mark.parametrize('timing', ['before-add', 'after-add'])
@pytest.mark.parametrize('target', ['pyproject.toml', 'uv.lock'])
def test_external_edit_around_git_add_aborts_before_commit_and_preserves_edit(repository, timing, target):
    repo, remote = repository
    before = snapshot(repository)
    before_bytes = {'pyproject.toml': before[2], 'uv.lock': before[3]}
    short = 'pyproject' if target == 'pyproject.toml' else 'lock'
    marker = f"# external-{'pre' if timing == 'before-add' else 'post'}-add-{short}"
    result = run_release(
        repository, dry_run=False, publish=True,
        git_hook_action=f'{timing}-{short}',
    )
    assert result.returncode != 0
    combined = ' '.join((result.stdout + result.stderr).split())
    assert '버전 파일 스테이징 중 외부 변경이 감지되어 커밋을 중단합니다' in combined
    assert not (repo / 'dist/installer').exists()
    assert git(repo, 'rev-parse', 'HEAD') == before[0]
    assert git(repo, 'tag', '--list', 'v0.2.0') == ''
    assert git(remote, 'show-ref') == before[4]
    assert marker in (repo / target).read_text(encoding='utf-8')
    other = 'uv.lock' if target == 'pyproject.toml' else 'pyproject.toml'
    assert (repo / other).read_bytes() == before_bytes[other]
    status_lines = subprocess.run(
        ['git', '-C', str(repo), 'status', '--porcelain'],
        check=True, capture_output=True, text=True, encoding='utf-8',
    ).stdout.splitlines()
    assert f'MM {target}' not in status_lines
    if timing == 'after-add':
        assert f' M {target}' in status_lines
    else:
        assert f'M  {target}' in status_lines
        assert git(repo, 'rev-parse', '--verify', f':{target}') == git(repo, 'hash-object', '--', target)


@pytest.mark.parametrize('target', ['pyproject.toml', 'uv.lock'])
def test_external_staged_edit_before_hash_object_is_preserved(repository, tmp_path, target):
    repo, remote = repository
    before = snapshot(repository)
    before_bytes = {'pyproject.toml': before[2], 'uv.lock': before[3]}
    head_oids = {
        'pyproject.toml': git(repo, 'rev-parse', '--verify', 'HEAD:pyproject.toml'),
        'uv.lock': git(repo, 'rev-parse', '--verify', 'HEAD:uv.lock'),
    }
    real_git = shutil.which('git')
    assert real_git
    short = 'pyproject' if target == 'pyproject.toml' else 'lock'
    marker = f'# external-before-hash-object-{short}'
    shim_dir = tmp_path / 'git-shim'
    shim_dir.mkdir()
    hook_fired = tmp_path / 'hook-fired.txt'
    hook_script = tmp_path / 'hash_object_hook.py'
    hook_script.write_text(
        'import pathlib, subprocess, sys\n'
        f'target = {target!r}\n'
        f'marker = {marker!r}\n'
        f'repo = pathlib.Path({str(repo)!r})\n'
        f'fired = pathlib.Path({str(hook_fired)!r})\n'
        f'real_git = {real_git!r}\n'
        'args = sys.argv[1:]\n'
        'if not fired.exists() and args and args[0] == "hash-object" and any(target in a for a in args):\n'
        '    p = repo / target\n'
        '    p.write_bytes(p.read_bytes() + f"\\n{marker}\\n".encode("utf-8"))\n'
        '    subprocess.run([real_git, "-C", str(repo), "add", "--", target], check=True)\n'
        '    fired.write_text("fired", encoding="utf-8")\n',
        encoding='utf-8',
    )
    write_git_wrapper(shim_dir, real_git, hook_script)
    result = run_release(
        repository, dry_run=False, publish=True,
        extra_path_entries=[shim_dir],
    )
    assert hook_fired.exists()
    assert result.returncode != 0
    combined = ' '.join((result.stdout + result.stderr).split())
    assert '버전 파일 스테이징 중 외부 변경이 감지되어 커밋을 중단합니다' in combined
    assert not (repo / 'dist/installer').exists()
    assert git(repo, 'rev-parse', 'HEAD') == before[0]
    assert git(repo, 'tag', '--list', 'v0.2.0') == ''
    assert git(remote, 'show-ref') == before[4]
    assert marker in (repo / target).read_text(encoding='utf-8')
    expected_external_oid = git(repo, 'hash-object', '--', target)
    actual_index_oid = git(repo, 'rev-parse', '--verify', f':{target}')
    assert actual_index_oid == expected_external_oid
    assert actual_index_oid != head_oids[target]
    other = 'uv.lock' if target == 'pyproject.toml' else 'pyproject.toml'
    assert (repo / other).read_bytes() == before_bytes[other]
    assert git(repo, 'rev-parse', '--verify', f':{other}') == head_oids[other]
    status_lines = subprocess.run(
        ['git', '-C', str(repo), 'status', '--porcelain'],
        check=True, capture_output=True, text=True, encoding='utf-8',
    ).stdout.splitlines()
    assert f'M  {target}' in status_lines
    assert f' M {target}' not in status_lines
    assert f'MM {target}' not in status_lines


def test_utf8_bom_console_input_encoding_preserves_blob_oid_match(repository):
    # CP65001(BOM 포함 UTF-8) 콘솔 입력 인코딩 환경(예: GitHub Actions windows-latest)에서도
    # git hash-object --stdin 기대 OID가 실제 인덱스 blob OID와 정확히 일치해야 한다.
    repo, _ = repository
    result = run_release(repository, dry_run=False, publish=True, utf8_bom_input=True)
    assert result.returncode == 0, result.stdout + result.stderr
    committed = set(git(repo, 'show', '--name-only', '--format=', 'HEAD').splitlines())
    assert committed == {'pyproject.toml', 'uv.lock'}


@pytest.mark.parametrize('target', ['pyproject.toml', 'uv.lock', 'both'])
def test_commit_failure_with_worktree_external_edit_clears_mm_and_preserves_edit(repository, target):
    repo, remote = repository
    before = snapshot(repository)
    before_bytes = {'pyproject.toml': before[2], 'uv.lock': before[3]}
    head_oids = {
        'pyproject.toml': git(repo, 'rev-parse', '--verify', 'HEAD:pyproject.toml'),
        'uv.lock': git(repo, 'rev-parse', '--verify', 'HEAD:uv.lock'),
    }
    action_suffix = {'pyproject.toml': 'pyproject', 'uv.lock': 'lock', 'both': 'both'}[target]
    edited_files = ['pyproject.toml', 'uv.lock'] if target == 'both' else [target]
    markers = {'pyproject.toml': '# external-commit-pyproject', 'uv.lock': '# external-commit-lock'}
    result = run_release(
        repository, dry_run=False, publish=True,
        git_hook_action=f'commit-fail-edit-{action_suffix}',
    )
    assert result.returncode != 0
    assert git(repo, 'rev-parse', 'HEAD') == before[0]
    assert git(repo, 'tag', '--list', 'v0.2.0') == ''
    assert git(remote, 'show-ref') == before[4]
    status_lines = subprocess.run(
        ['git', '-C', str(repo), 'status', '--porcelain'],
        check=True, capture_output=True, text=True, encoding='utf-8',
    ).stdout.splitlines()
    for name in ('pyproject.toml', 'uv.lock'):
        if name in edited_files:
            assert markers[name] in (repo / name).read_text(encoding='utf-8')
            assert f' M {name}' in status_lines
            assert f'MM {name}' not in status_lines
            assert git(repo, 'rev-parse', '--verify', f':{name}') == head_oids[name]
        else:
            assert (repo / name).read_bytes() == before_bytes[name]
            assert git(repo, 'rev-parse', '--verify', f':{name}') == head_oids[name]
    assert '다른 작업 파일 변경이 있어 자동 복구하지 않습니다' in result.stdout


@pytest.mark.parametrize('phase', ['uv-lock-fail', 'commit-fail'])
@pytest.mark.parametrize('target', ['pyproject.toml', 'uv.lock', 'both'])
def test_external_staged_index_is_preserved_on_precommit_failure(repository, phase, target):
    repo, remote = repository
    before = snapshot(repository)
    before_bytes = {'pyproject.toml': before[2], 'uv.lock': before[3]}
    head_oids = {
        'pyproject.toml': git(repo, 'rev-parse', '--verify', 'HEAD:pyproject.toml'),
        'uv.lock': git(repo, 'rev-parse', '--verify', 'HEAD:uv.lock'),
    }
    staged_files = ['pyproject.toml', 'uv.lock'] if target == 'both' else [target]
    if phase == 'uv-lock-fail':
        uv_mode = {'pyproject.toml': 'pyproject-only', 'uv.lock': 'uv-lock-only', 'both': 'both'}[target]
        markers = {'pyproject.toml': '# external-pyproject-edit', 'uv.lock': '# external-lock-edit'}
        result = run_release(
            repository, dry_run=False, publish=True,
            uv_fail=True, uv_fail_mode=uv_mode, uv_fail_stage=True,
        )
    else:
        action_suffix = {'pyproject.toml': 'pyproject', 'uv.lock': 'lock', 'both': 'both'}[target]
        markers = {'pyproject.toml': '# external-staged-pyproject', 'uv.lock': '# external-staged-lock'}
        result = run_release(
            repository, dry_run=False, publish=True,
            git_hook_action=f'commit-fail-stage-{action_suffix}',
        )
    assert result.returncode != 0
    assert git(repo, 'rev-parse', 'HEAD') == before[0]
    assert git(repo, 'tag', '--list', 'v0.2.0') == ''
    assert git(remote, 'show-ref') == before[4]
    status_lines = subprocess.run(
        ['git', '-C', str(repo), 'status', '--porcelain'],
        check=True, capture_output=True, text=True, encoding='utf-8',
    ).stdout.splitlines()
    for name in ('pyproject.toml', 'uv.lock'):
        if name in staged_files:
            assert markers[name] in (repo / name).read_text(encoding='utf-8')
            expected_oid = git(repo, 'hash-object', '--', name)
            actual_index_oid = git(repo, 'rev-parse', '--verify', f':{name}')
            assert actual_index_oid == expected_oid
            assert actual_index_oid != head_oids[name]
            assert f'M  {name}' in status_lines
            assert f' M {name}' not in status_lines
            assert f'MM {name}' not in status_lines
        else:
            assert (repo / name).read_bytes() == before_bytes[name]
            assert git(repo, 'rev-parse', '--verify', f':{name}') == head_oids[name]
    assert '다른 작업 파일 변경이 있어 자동 복구하지 않습니다' in result.stdout


def test_pip_only_stub_uv_flow_still_updates_and_commits_uv_lock(repository):
    repo, _ = repository
    result = run_release(repository, dry_run=False, publish=True, stub_uv=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'version = "0.2.0"' in (repo / 'uv.lock').read_text(encoding='utf-8')
    committed = set(git(repo, 'show', '--name-only', '--format=', 'HEAD').splitlines())
    assert committed == {'pyproject.toml', 'uv.lock'}


@pytest.mark.parametrize('dry_run', [True, False])
def test_release_rejects_mismatched_python_patch_version(repository, dry_run):
    repo, remote = repository
    (repo / '.python-version').write_text('3.10.99\n', encoding='utf-8')
    git(repo, 'add', '.python-version')
    git(repo, 'commit', '-m', '테스트용 파이썬 버전 변경')
    advanced = git(repo, 'rev-parse', 'HEAD')
    git(remote, 'fetch', str(repo), 'main')
    git(remote, 'update-ref', 'refs/heads/main', advanced)
    git(repo, 'update-ref', 'refs/remotes/origin/main', advanced)
    before = snapshot(repository)
    result = run_release(repository, dry_run=dry_run, real_python_check=True)
    assert result.returncode != 0
    assert '3.10.99' in result.stdout + result.stderr
    assert '다릅니다' in result.stdout + result.stderr
    assert snapshot(repository) == before
    assert not (repo / 'dist').exists()


def test_non_ci_python_build_rejected_by_default_and_disables_patch_when_opted_in(repository):
    repo, remote = repository
    if (repo / '.python-version').read_bytes() != b'3.10.11\n':
        (repo / '.python-version').write_bytes(b'3.10.11\n')
        git(repo, 'add', '.python-version')
        git(repo, 'commit', '-m', '테스트용 3.10.11 고정')
        advanced = git(repo, 'rev-parse', 'HEAD')
        git(remote, 'fetch', str(repo), 'main')
        git(remote, 'update-ref', 'refs/heads/main', advanced)
        git(repo, 'update-ref', 'refs/remotes/origin/main', advanced)

    uv_managed_sig = '3.10.11 (main, May  7 2023, 19:06:10) [MSC v.1929 64 bit (AMD64)]'
    before = snapshot(repository)
    rejected = run_release(
        repository, dry_run=False, previous='same', publish=True,
        real_python_check=True, python_actual='3.10.11', python_sys_version=uv_managed_sig,
    )
    assert rejected.returncode != 0
    assert 'tags/v3.10.11:7d4cc5a' in rejected.stdout + rejected.stderr
    assert snapshot(repository) == before
    assert not (repo / 'dist').exists()

    # -AllowDifferentPythonBuild 지정 시 이전 지문이 같아도 패치 생성·업로드를 강제로 비활성화한다.
    opted_in = run_release(
        repository, dry_run=False, previous='same', publish=True,
        allow_different_python_build=True,
        real_python_check=True, python_actual='3.10.11', python_sys_version=uv_managed_sig,
    )
    assert opted_in.returncode == 0, opted_in.stdout + opted_in.stderr
    assert '전체 설치 전용으로 발행됩니다' in ' '.join((opted_in.stdout + opted_in.stderr).split())
    assert not (repo / 'dist/installer/VideoCabinet-Patch-0.2.0.exe').exists()
    arguments = json.loads((repo / 'dist/upload-arguments.json').read_text(encoding='utf-8-sig'))
    assets = {Path(arg).name for arg in arguments[3:arguments.index('--repo')]}
    assert assets == {
        'VideoCabinet-Setup-0.2.0.exe', 'VideoCabinet-Setup-0.2.0.exe.sha256',
        'update-manifest.json', 'update-manifest.json.sig',
    }
    output = repo / 'dist/installer/0.2.0/update-manifest.json'
    manifest = verify_manifest(output.read_bytes(), output.with_suffix('.json.sig').read_bytes(),
                               public_key=bytes.fromhex(os.environ['RELEASE_TEST_PUBLIC']))
    assert manifest.patch_available is False
    assert manifest.patch is None
    assert manifest.previous_runtime_fingerprint is None


@pytest.mark.parametrize('dry_run,build,ran', [(True, False, False), (True, True, True), (False, False, True)])
def test_full_tests_run_before_version_commit_except_plan_only_dry_run(repository, dry_run, build, ran):
    repo, _ = repository
    result = run_release(repository, dry_run=dry_run, build=build, publish=True)
    assert result.returncode == 0, result.stdout + result.stderr
    marker = repo / 'dist/tests-ran.txt'
    assert marker.exists() == ran
    if ran:
        # 버전 커밋 전(pyproject.toml이 아직 이전 버전)에 한 번만 실행한다.
        assert marker.read_text(encoding='utf-8').splitlines() == ['0.1.0']
    else:
        assert '빌드 전에 전체 테스트(scripts/run_tests.ps1)를 실행' in result.stdout


@pytest.mark.parametrize('kind,message', [('fail', '테스트가 실패했습니다(1)'), ('dirty', '테스트가 작업 트리를 바꿨습니다')])
def test_failed_or_dirty_tests_stop_before_version_commit_build_or_publish(repository, kind, message):
    repo, _ = repository
    before = snapshot(repository)
    result = run_release(repository, dry_run=False, publish=True,
                         tests_fail=kind == 'fail', tests_dirty=kind == 'dirty')
    assert result.returncode != 0
    assert message in result.stdout + result.stderr
    assert snapshot(repository) == before
    assert not (repo / 'dist/installer').exists()
    assert not (repo / 'dist/upload-arguments.json').exists()
    if kind == 'dirty':
        assert (repo / 'tests-change.txt').read_text() == 'leftover'
    else:
        assert git(repo, 'status', '--porcelain') == ''
    assert "RESTORED_ENCODING=949" in result.stdout


def test_skip_tests_warns_and_still_publishes(repository):
    repo, _ = repository
    result = run_release(repository, dry_run=False, publish=True, skip_tests=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (repo / 'dist/tests-ran.txt').exists()
    assert '-SkipTests: 전체 테스트를 건너뜁니다' in result.stdout + result.stderr
    assert (repo / 'dist/upload-arguments.json').exists()


def test_patch_assets_are_in_failure_recovery_instructions(repository):
    result = run_release(repository, dry_run=False, previous='same')
    assert result.returncode != 0
    upload = result.stdout.split('gh release upload v0.2.0', 1)[1]
    for name in ('VideoCabinet-Patch-0.2.0.exe', 'update-manifest.json', 'update-manifest.json.sig'):
        assert name in upload


@pytest.mark.parametrize('previous', ['first', 'same', 'unsigned', 'bad-signature'])
def test_dry_run_without_bundle_has_definite_fallback(repository, previous):
    before = snapshot(repository)
    result = run_release(repository, previous=previous, key_state='missing')
    assert result.returncode == 0, result.stdout + result.stderr
    assert snapshot(repository) == before
    assert '새 지문: 미정' in result.stdout
    if previous == 'same':
        assert '패치 가능: 미정' in result.stdout
        assert '-DryRun -Build' in result.stdout
    else:
        assert '패치 가능: False' in result.stdout
        assert '조건부:' not in result.stdout
        assert '패치 생성·업로드 제외' in result.stdout
        if previous == 'first':
            assert '첫 릴리스: 패치 없음, 전체 설치만' in result.stdout


@pytest.mark.parametrize('outcome', ['success', 'build-failure', 'wrong-password', 'missing-password'])
def test_encrypted_key_password_is_scoped_and_cleared(repository, monkeypatch, outcome):
    from cryptography.hazmat.primitives import serialization

    key_path = Path(os.environ['RELEASE_TEST_KEY'])
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    password = 'synthetic-release-secret'
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.BestAvailableEncryption(password.encode())))
    if outcome == 'missing-password':
        monkeypatch.delenv('MVM_UPDATE_SIGNING_PASSWORD', raising=False)
    else:
        monkeypatch.setenv('MVM_UPDATE_SIGNING_PASSWORD', 'wrong-secret' if outcome == 'wrong-password' else password)
    before = snapshot(repository)
    result = run_release(repository, dry_run=False, publish=True, build_fail=outcome == 'build-failure')
    assert (result.returncode == 0) == (outcome == 'success'), result.stdout + result.stderr
    assert 'PASSWORD_ENV_CLEARED=True' in result.stdout
    assert password not in result.stdout + result.stderr
    assert 'wrong-secret' not in result.stdout + result.stderr
    if outcome != 'success':
        assert snapshot(repository) == before
    else:
        output = repository[0] / 'dist/installer/0.2.0/update-manifest.json'
        assert verify_manifest(output.read_bytes(), output.with_suffix('.json.sig').read_bytes(),
                               public_key=key.public_key().public_bytes_raw()).version == '0.2.0'


@pytest.mark.parametrize('damaged', [False, True])
def test_patch_only_build_validates_bundle_and_never_rebuilds_full_installer(repository, damaged):
    repo, _ = repository
    for name in ('build.ps1', 'bundle_fingerprint.py', 'patch_payload.py', 'installer_metadata.py'):
        shutil.copyfile(ROOT / 'scripts' / name, repo / 'scripts' / name)
    # Large production bundle/license checks are replaced; fingerprint and payload checks are real.
    (repo / 'scripts/check_bundle.py').write_text('print("synthetic bundle")')
    app = repo / 'dist/my-video-manager'
    shutil.copytree(repo / 'scripts/synthetic-bundle', app)
    for name, data in {'my-video-manager.exe': 'exe', 'THIRD-PARTY-NOTICES.txt': 'license',
                       'licenses/test.txt': 'license', 'my_video_manager/build-version.txt': '0.2.0',
                       'my_video_manager/web/index.html': 'html'}.items():
        path = app / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
    if damaged:
        (app / NATIVE_FILES[0]).write_bytes(b'changed runtime')
    compiler = repo / 'compiler.ps1'
    compiler.write_text('''
[IO.File]::WriteAllText((Join-Path (Get-Location) 'dist/compiler-arguments.json'), (ConvertTo-Json @($args)))
$global:LASTEXITCODE = 0
''', encoding='utf-8-sig')
    full = repo / 'dist/installer/VideoCabinet-Setup-0.2.0.exe'
    full.parent.mkdir()
    full.write_bytes(b'preserve full installer')
    env = {key: value for key, value in os.environ.items() if key.lower() != 'psmodulepath'}
    result = subprocess.run([POWERSHELL, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                             str(repo / 'scripts/build.ps1'), '-Version', '0.2.0', '-SkipPyInstaller',
                             '-PatchOnly', '-InnoCompiler', str(compiler)],
                            env=env, capture_output=True, timeout=CHILD_READY_TIMEOUT)
    assert (result.returncode != 0) == damaged, result.stdout + result.stderr
    assert full.read_bytes() == b'preserve full installer'
    compiled = repo / 'dist/compiler-arguments.json'
    assert compiled.exists() != damaged
    if not damaged:
        arguments = json.loads(compiled.read_text(encoding='utf-8-sig'))
        assert any(arg.startswith('/DPatchInclude=') for arg in arguments)
        # 표시 이름 include는 패치 전용 빌드에서도 Inno 컴파일 직전에 만든다.
        display_name = next(arg.split('=', 1)[1] for arg in arguments
                            if arg.startswith('/DDisplayNameInclude='))
        assert Path(display_name).read_bytes().startswith(b'\xef\xbb\xbf')
        assert DISPLAY_NAME in Path(display_name).read_text(encoding='utf-8-sig')
        assert (repo / 'build/patch-payload.iss').exists()
