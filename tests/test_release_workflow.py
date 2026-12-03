"""GitHub Actions 릴리스 워크플로우·공유 메타데이터·서명 키 준비·Inno Setup 설치 회귀 검증."""

import base64
import hashlib
import importlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest
import yaml

from my_video_manager.app_version import RELEASE_REPOSITORY
from my_video_manager import update_manifest

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_FILES = (
    ROOT / '.github/workflows/release.yml',
    ROOT / '.github/workflows/windows-tests.yml',
    ROOT / '.github/actions/setup-windows-build/action.yml',
    ROOT / '.github/actions/run-release-build/action.yml',
)


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding='utf-8'))


def _iter_steps(doc: dict):
    if 'runs' in doc and isinstance(doc['runs'], dict):
        for step in doc['runs'].get('steps', ()):
            yield ('composite', step)
    for job_id, job in (doc.get('jobs') or {}).items():
        if isinstance(job, dict):
            for step in job.get('steps', ()):
                yield (job_id, step)


@pytest.fixture
def release_tools(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    return (
        importlib.import_module('release_metadata'),
        importlib.import_module('generate_update_key'),
        importlib.import_module('install_inno_setup'),
    )


def test_workflow_yaml_files_parse_and_avoid_untrusted_run_interpolation():
    forbidden = re.compile(r'\$\{\{\s*(github\.event\.|github\.head_ref|github\.ref|inputs\.|secrets\.)')
    for path in WORKFLOW_FILES:
        doc = _load_yaml(path)
        assert isinstance(doc, dict), path
        for scope, step in _iter_steps(doc):
            run_script = step.get('run')
            if isinstance(run_script, str):
                assert not forbidden.search(run_script), (
                    f'{path.name} ({scope}/{step.get("name")}): run 본문에 표현식 직접 보간 금지'
                )


def test_release_workflow_permissions_environment_and_secret_scoping():
    release = _load_yaml(ROOT / '.github/workflows/release.yml')
    windows_tests = _load_yaml(ROOT / '.github/workflows/windows-tests.yml')
    setup_action = _load_yaml(ROOT / '.github/actions/setup-windows-build/action.yml')
    build_action = _load_yaml(ROOT / '.github/actions/run-release-build/action.yml')

    # PyYAML 1.1 parses bare `on:` as boolean True.
    release_on = release.get('on') or release.get(True)
    assert release_on['push']['tags'] == ['v*.*.*']
    dispatch_inputs = release_on['workflow_dispatch']['inputs']
    assert dispatch_inputs['dry_run']['default'] is True
    assert dispatch_inputs['skip_tests']['default'] is False

    tests_on = windows_tests.get('on') or windows_tests.get(True)
    assert 'workflow_call' in tests_on

    # 최소 권한: 워크플로우 기본 contents: read, build-and-release만 contents: write + release environment.
    assert release['permissions'] == {'contents': 'read'}
    jobs = release['jobs']
    assert jobs['preflight']['permissions'] == {'contents': 'read'}
    assert 'environment' not in jobs['preflight']
    assert jobs['test']['uses'] == './.github/workflows/windows-tests.yml'
    assert jobs['build-dry-run']['permissions'] == {'contents': 'read'}
    assert 'environment' not in jobs['build-dry-run']
    assert jobs['build-and-release']['permissions'] == {'contents': 'write'}
    assert jobs['build-and-release']['environment'] == 'release'
    assert jobs['build-and-release']['timeout-minutes'] == 60

    # 비밀값 최소 범위 노출 검증:
    # - UPDATE_SIGNING_KEY_PEM은 prepare-key 스텝에만
    # - UPDATE_SIGNING_PASSWORD는 preflight·sign 스텝에만
    # - composite action 및 dry-run 잡에는 시크릿 참조가 전혀 없어야 한다.
    for path in (ROOT / '.github/actions/setup-windows-build/action.yml',
                 ROOT / '.github/actions/run-release-build/action.yml'):
        text = path.read_text(encoding='utf-8')
        assert 'UPDATE_SIGNING_KEY_PEM' not in text
        assert 'UPDATE_SIGNING_PASSWORD' not in text
    dry_run_text = yaml.safe_dump(jobs['build-dry-run'], allow_unicode=True)
    assert 'UPDATE_SIGNING_KEY_PEM' not in dry_run_text
    assert 'UPDATE_SIGNING_PASSWORD' not in dry_run_text

    pem_steps = []
    pw_steps = []
    cleanup_steps = []
    release_create_runs = []
    for step in jobs['build-and-release']['steps']:
        env_text = json.dumps(step.get('env') or {})
        run_text = step.get('run') or ''
        if 'UPDATE_SIGNING_KEY_PEM' in env_text:
            pem_steps.append(step['name'])
        if 'UPDATE_SIGNING_PASSWORD' in env_text:
            pw_steps.append(step['name'])
        if step.get('if') == 'always()' and 'mvm-keys' in run_text and 'Remove-Item' in run_text:
            cleanup_steps.append(step['name'])
        if 'gh release create' in run_text:
            release_create_runs.append(run_text)

    assert len(pem_steps) == 1
    assert len(pw_steps) == 2
    assert len(cleanup_steps) == 1
    assert len(release_create_runs) == 1
    assert '--draft' in release_create_runs[0]
    assert '--verify-tag' in release_create_runs[0]

    # Python 패치 버전 및 uv.lock 동기화 정합성(windows-tests.yml == setup-windows-build).
    wt_python = next(s['with']['python-version'] for s in windows_tests['jobs']['pytest']['steps']
                     if str(s.get('uses', '')).startswith('actions/setup-python@'))
    rel_python = next(s['with']['python-version'] for s in setup_action['runs']['steps']
                      if str(s.get('uses', '')).startswith('actions/setup-python@'))
    assert wt_python == rel_python == '3.10.11'

    setup_text = yaml.safe_dump(setup_action, allow_unicode=True)
    assert 'Set-MpPreference -DisableRealtimeMonitoring $true' in setup_text
    assert 'uv sync --frozen' in setup_text
    assert 'install_inno_setup.py' in setup_text
    assert 'install_libmpv.py' in setup_text

    build_text = yaml.safe_dump(build_action, allow_unicode=True)
    assert 'scripts/build.ps1' in build_text
    assert 'test_patch_installer.py' in build_text
    assert '-SkipPyInstaller -PatchOnly' in build_text
    assert 'release_metadata.py' in build_text


def test_release_ps1_uses_single_source_of_truth_from_release_metadata(release_tools):
    meta, _, _ = release_tools
    script = (ROOT / 'scripts/release.ps1').read_text(encoding='utf-8-sig')
    assert meta.MANIFEST_FILENAME == update_manifest.FILENAME
    assert '$RenameNote' not in script
    assert '$FullInstallNote' not in script
    assert "'notes'" in script
    assert "'checksum'" in script


def test_uv_lock_pins_bundle_contract_versions_and_matches_pyproject():
    pyproject = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
    lock = tomllib.loads((ROOT / 'uv.lock').read_text(encoding='utf-8'))
    packages: dict[str, set[str]] = {}
    for entry in lock.get('package', ()):
        packages.setdefault(entry['name'], set()).add(entry['version'])

    assert packages['my-video-manager'] == {pyproject['project']['version']}
    assert packages['av'] == {'17.1.0'}
    assert packages['tokenizers'] == {'0.23.3'}
    assert packages['ctranslate2'] == {'4.8.3'}
    assert packages['pyinstaller'] == {'6.16.0'}
    assert packages['cryptography'] == {'50.0.2'}
    assert packages['pyside6'] == {'6.10.2'}
    assert '1.23.2' in packages['onnxruntime']


def test_decode_pem_secret_supports_raw_and_base64_and_never_echoes_secret(release_tools):
    _, keytool, _ = release_tools
    key = Ed25519PrivateKey.generate()
    plain_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode('ascii')
    encrypted_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(b'test-passphrase'),
    ).decode('ascii')

    for raw in (
        plain_pem,
        plain_pem.replace('\n', '\r\n'),
        encrypted_pem,
        base64.b64encode(plain_pem.encode('ascii')).decode('ascii'),
        base64.b64encode(encrypted_pem.encode('ascii')).decode('ascii'),
    ):
        decoded = keytool.decode_pem_secret(raw)
        assert decoded.endswith(b'\n')
        assert b'\r' not in decoded

    secret_marker = 'SUPER-SENSITIVE-TOKEN-DO-NOT-ECHO'
    for bad in ('', '   ', secret_marker, base64.b64encode(secret_marker.encode()).decode('ascii')):
        with pytest.raises(ValueError) as exc_info:
            keytool.decode_pem_secret(bad)
        assert secret_marker not in str(exc_info.value)


def test_materialize_signing_key_enforces_acl_and_loads_with_password(release_tools, monkeypatch):
    meta, keytool, _ = release_tools
    key = Ed25519PrivateKey.generate()
    password = 'ci-test-signing-password'
    encrypted_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(password.encode('utf-8')),
    ).decode('ascii')
    encoded_secret = base64.b64encode(encrypted_pem.encode('ascii')).decode('ascii')

    with tempfile.TemporaryDirectory(prefix='mvm-key-test-') as temp_dir:
        key_path = Path(temp_dir) / 'mvm-keys' / 'update-ed25519.pem'
        info = keytool.materialize_signing_key(key_path, encoded_secret)
        assert info['encrypted'] is True
        assert info['acl'] == 'verified'
        assert key_path.is_file()

        monkeypatch.setenv(keytool.PASSWORD_ENV, password)
        monkeypatch.setattr(update_manifest, 'UPDATE_PUBLIC_KEY', key.public_key().public_bytes_raw())
        loaded = meta.checked_signing_key(key_path)
        assert loaded.public_key().public_bytes_raw() == key.public_key().public_bytes_raw()

        # 기존 키 파일은 덮어쓰지 않는다.
        with pytest.raises(FileExistsError):
            keytool.materialize_signing_key(key_path, encoded_secret)

        # ACL 검증 실패 시 임시 키 파일을 남기지 않는다.
        bad_key_path = Path(temp_dir) / 'mvm-keys-bad' / 'update-ed25519.pem'
        with pytest.raises(ValueError, match='simulated acl failure'):
            keytool.materialize_signing_key(
                bad_key_path, encoded_secret,
                check_file=lambda p: (_ for _ in ()).throw(ValueError('simulated acl failure')),
            )
        assert not bad_key_path.exists()

    # 저장소 내부 경로는 거부한다.
    with pytest.raises(ValueError, match='outside repositories'):
        keytool.materialize_signing_key(ROOT / 'dist/forbidden.pem', encoded_secret)


def test_notes_skips_current_tag_on_tag_push_and_includes_rename_note(release_tools, tmp_path):
    meta, _, _ = release_tools
    repo = tmp_path / 'repo'
    repo.mkdir()

    def git(*args):
        subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True, encoding='utf-8')

    git('init', '-b', 'main')
    git('config', 'user.name', '테스트')
    git('config', 'user.email', 'test@example.invalid')
    git('config', 'commit.gpgsign', 'false')
    git('commit', '--allow-empty', '-m', '이전 버전 커밋')
    git('tag', '-a', 'v0.9.0', '-m', '0.9.0')
    git('commit', '--allow-empty', '-m', 'VideoCabinet 릴리스 워크플로우 추가')
    # GitHub Actions 태그 푸시 상황 재현: 현재 태그 v0.10.0이 이미 HEAD에 붙어 있다.
    git('tag', '-a', 'v0.10.0', '-m', '0.10.0')

    collected = meta.collect_release_subjects('0.10.0', repo=repo)
    assert collected['previous_tag'] == 'v0.9.0'
    assert collected['range'] == 'v0.9.0..HEAD'
    assert collected['subjects'] == ['VideoCabinet 릴리스 워크플로우 추가']

    full_only = meta.format_release_notes(collected['subjects'], patch_available=False)
    assert '**VideoCabinet**' in full_only['notes']
    assert '상영실' not in full_only['notes']
    assert meta.FULL_INSTALL_NOTE in full_only['notes']
    assert full_only['notes'].endswith('- VideoCabinet 릴리스 워크플로우 추가')

    with_patch = meta.format_release_notes(collected['subjects'], patch_available=True)
    assert '**VideoCabinet**' in with_patch['notes']
    assert meta.FULL_INSTALL_NOTE not in with_patch['notes']


def test_write_sha256_checksum_format(release_tools, tmp_path):
    meta, _, _ = release_tools
    target = tmp_path / 'MyVideoManager-Setup-0.10.0.exe'
    payload = b'synthetic installer payload'
    target.write_bytes(payload)
    result = meta.write_sha256_checksum(target)
    expected_digest = hashlib.sha256(payload).hexdigest()
    assert result['sha256'] == expected_digest
    checksum_path = tmp_path / 'MyVideoManager-Setup-0.10.0.exe.sha256'
    assert checksum_path.read_bytes() == f'{expected_digest}  {target.name}\n'.encode('utf-8')


def test_ci_preflight_validation_matrix(release_tools, tmp_path):
    meta, _, _ = release_tools
    pyproject = tmp_path / 'pyproject.toml'
    pyproject.write_text('[project]\nname = "my-video-manager"\nversion = "0.10.0"\n', encoding='utf-8')

    def ok_api(endpoint, *, optional=False, binary=False):
        if endpoint.endswith('/releases/tags/v0.10.0'):
            return None
        return b'{}'

    def ok_git(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, '', '')

    def not_ancestor_git(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, '', '')

    # 태그 푸시 정상 경로: skip_tests/dry_run 입력과 무관하게 항상 release + run_tests=True.
    result = meta.ci_preflight(
        event_name='push', ref_type='tag', ref_name='v0.10.0', dry_run='true', skip_tests='true',
        pyproject=pyproject, api=ok_api, run=ok_git,
    )
    assert result == {
        'mode': 'release', 'version': '0.10.0', 'tag': 'v0.10.0',
        'repository': RELEASE_REPOSITORY, 'run_tests': True, 'project_version': '0.10.0',
    }

    # 버전 불일치 거부.
    with pytest.raises(ValueError, match='pyproject.toml'):
        meta.ci_preflight(
            event_name='push', ref_type='tag', ref_name='v0.11.0',
            pyproject=pyproject, api=ok_api, run=ok_git,
        )

    # X.Y.Z 형식 위반 거부.
    for bad_tag in ('v0.10', 'v01.10.0', 'v0.10.0-rc1', '0.10.0'):
        with pytest.raises(ValueError):
            meta.ci_preflight(
                event_name='push', ref_type='tag', ref_name=bad_tag,
                pyproject=pyproject, api=ok_api, run=ok_git,
            )

    # origin/main 조상 아닌 커밋 거부.
    with pytest.raises(ValueError, match='조상'):
        meta.ci_preflight(
            event_name='push', ref_type='tag', ref_name='v0.10.0',
            pyproject=pyproject, api=ok_api, run=not_ancestor_git,
        )

    # 이미 존재하는 Release 거부.
    with pytest.raises(ValueError, match='이미 있는 Release'):
        meta.ci_preflight(
            event_name='push', ref_type='tag', ref_name='v0.10.0',
            pyproject=pyproject, api=lambda endpoint, **kw: b'{"id": 1}', run=ok_git,
        )

    # workflow_dispatch dry_run=true: 브랜치에서도 동작, 기본 버전은 pyproject.toml.
    dry = meta.ci_preflight(
        event_name='workflow_dispatch', ref_type='branch', ref_name='main',
        dry_run='true', skip_tests='true', pyproject=pyproject, api=ok_api, run=not_ancestor_git,
    )
    assert dry['mode'] == 'dry-run'
    assert dry['version'] == '0.10.0'
    assert dry['run_tests'] is False

    # workflow_dispatch dry_run=false는 브랜치에서 거부.
    with pytest.raises(ValueError, match='태그'):
        meta.ci_preflight(
            event_name='workflow_dispatch', ref_type='branch', ref_name='main',
            dry_run='false', pyproject=pyproject, api=ok_api, run=ok_git,
        )


def test_check_release_absent_detects_existing_draft_release(release_tools):
    meta, _, _ = release_tools

    def api_with_draft(endpoint, *, optional=False, binary=False):
        if endpoint.endswith('/releases/tags/v0.10.0'):
            return None  # GitHub /releases/tags/<tag> returns 404 for drafts.
        if '/releases?' in endpoint:
            return json.dumps([{'tag_name': 'v0.10.0', 'draft': True}]).encode('utf-8')
        return b'{}'

    assert meta.check_release_absent(RELEASE_REPOSITORY, 'v0.10.0', api=api_with_draft, include_drafts=False)['absent']
    with pytest.raises(ValueError, match='초안 포함'):
        meta.check_release_absent(RELEASE_REPOSITORY, 'v0.10.0', api=api_with_draft, include_drafts=True)


def test_previous_release_allow_equal_only_for_dry_run(release_tools, monkeypatch):
    meta, _, _ = release_tools
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(update_manifest, 'UPDATE_PUBLIC_KEY', key.public_key().public_bytes_raw())
    data = update_manifest.encode_manifest(update_manifest.UpdateManifest(
        1, '0.10.0', 'a' * 64, None, update_manifest.UpdateAsset('full.exe', 10, 'b' * 64), None, False,
    ))
    sig = key.sign(data)

    def api(endpoint, **kwargs):
        if endpoint.endswith('/latest'):
            return json.dumps({
                'tag_name': 'v0.10.0', 'draft': False, 'prerelease': False,
                'assets': [{'name': 'update-manifest.json', 'id': 1}, {'name': 'update-manifest.json.sig', 'id': 2}],
            }).encode('utf-8')
        return sig if endpoint.endswith('/2') else data

    with pytest.raises(ValueError, match='lower'):
        meta.previous_release(RELEASE_REPOSITORY, '0.10.0', api=api)
    allowed = meta.previous_release(RELEASE_REPOSITORY, '0.10.0', api=api, allow_equal=True)
    assert allowed['authentication'] == 'verified'
    assert allowed['runtime_fingerprint'] == 'a' * 64
    with pytest.raises(ValueError, match='lower'):
        meta.previous_release(RELEASE_REPOSITORY, '0.9.9', api=api, allow_equal=True)


def test_install_inno_setup_verifies_sha256_and_uses_cache(release_tools, tmp_path, monkeypatch):
    _, _, inno = release_tools
    payload = b'fake-innosetup-6.5.4-installer'
    monkeypatch.setattr(inno, 'SHA256', hashlib.sha256(payload).hexdigest())

    install_dir = tmp_path / 'inno-dir'
    cache_dir = tmp_path / 'cache'
    downloads = []
    runs = []

    def fake_urlopen(url, timeout=120):
        downloads.append(url)
        return io.BytesIO(payload)

    def fake_run(cmd, check=True, timeout=300):
        runs.append(cmd)
        (install_dir / 'ISCC.exe').write_bytes(b'compiler')
        return subprocess.CompletedProcess(cmd, 0)

    compiler = inno.install(install_dir, cache_dir, urlopen=fake_urlopen, run=fake_run)
    assert compiler == (install_dir / 'ISCC.exe').resolve()
    assert len(downloads) == 1
    assert len(runs) == 1
    assert '/VERYSILENT' in runs[0] and '/CURRENTUSER' in runs[0]

    # 두 번째 호출은 캐시 스탬프 히트로 다운로드·설치를 모두 건너뛴다.
    compiler2 = inno.install(install_dir, cache_dir, urlopen=fake_urlopen, run=fake_run)
    assert compiler2 == compiler
    assert len(downloads) == 1
    assert len(runs) == 1

    # SHA-256 불일치는 설치 실행 전에 즉시 차단하고 .part를 남기지 않는다.
    bad_install = tmp_path / 'bad-install'
    bad_cache = tmp_path / 'bad-cache'
    with pytest.raises(RuntimeError, match='SHA-256 불일치'):
        inno.install(bad_install, bad_cache, urlopen=lambda *a, **k: io.BytesIO(b'tampered'), run=fake_run)
    assert not list(bad_cache.glob('*.part'))
    assert len(runs) == 1


def test_release_metadata_ci_preflight_runs_without_cryptography():
    """ubuntu-latest preflight 잡은 cryptography 설치 없이 stdlib만으로 ci-preflight를 실행한다."""
    code = """
import sys
sys.meta_path.insert(0, type('BlockCrypto', (), {
    'find_spec': staticmethod(lambda name, *a, **k: (_ for _ in ()).throw(ModuleNotFoundError(name))
                              if name == 'cryptography' or name.startswith('cryptography.') else None)
})())
sys.path.insert(0, sys.argv[1])
import release_metadata
result = release_metadata.ci_preflight(
    event_name='workflow_dispatch', ref_type='branch', ref_name='main', dry_run='true',
)
assert result['mode'] == 'dry-run'
"""
    proc = subprocess.run(
        [sys.executable, '-c', code, str(ROOT / 'scripts')],
        cwd=ROOT, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
