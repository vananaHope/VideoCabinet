"""GitHub Actions 릴리스 워크플로우·보안 경계·공유 메타데이터·서명 키 준비·Inno Setup 설치 회귀 검증."""

import base64
import copy
import hashlib
import importlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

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
SIGNING_SECRETS = ('UPDATE_SIGNING_KEY_PEM', 'UPDATE_SIGNING_PASSWORD')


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


def _eval_gha_if(expr: str, ctx: dict) -> bool:
    """Evaluate the workflow's job-level `if` boolean expression on a concrete state."""
    tokens = re.findall(
        r"&&|\|\||==|!=|[!()]|'[^']*'|[A-Za-z_][A-Za-z0-9_.\-]*\(\)|[A-Za-z_][A-Za-z0-9_.\-]*",
        expr,
    )
    pos = 0

    def peek():
        return tokens[pos] if pos < len(tokens) else None

    def consume(expected=None):
        nonlocal pos
        tok = tokens[pos]
        if expected is not None and tok != expected:
            raise AssertionError(f'Expected {expected}, got {tok}')
        pos += 1
        return tok

    def parse_or():
        val = parse_and()
        while peek() == '||':
            consume('||')
            right = parse_and()
            val = bool(val) or bool(right)
        return val

    def parse_and():
        val = parse_not()
        while peek() == '&&':
            consume('&&')
            right = parse_not()
            val = bool(val) and bool(right)
        return val

    def parse_not():
        if peek() == '!':
            consume('!')
            return not bool(parse_not())
        return parse_cmp()

    def parse_cmp():
        left = parse_atom()
        if peek() in ('==', '!='):
            op = consume()
            right = parse_atom()
            return (left == right) if op == '==' else (left != right)
        return left

    def parse_atom():
        tok = consume()
        if tok == '(':
            val = parse_or()
            consume(')')
            return val
        if tok.startswith("'") and tok.endswith("'"):
            return tok[1:-1]
        if tok == 'always()':
            return True
        if tok == 'cancelled()':
            return bool(ctx['cancelled'])
        if tok == 'success()':
            return ctx['preflight_result'] == 'success' and ctx['test_result'] == 'success'
        mapping = {
            'needs.preflight.result': ctx['preflight_result'],
            'needs.test.result': ctx['test_result'],
            'needs.preflight.outputs.run_tests': ctx['run_tests'],
            'needs.preflight.outputs.mode': ctx['mode'],
        }
        if tok in mapping:
            return mapping[tok]
        raise AssertionError(f'Unsupported expression token: {tok}')

    result = bool(parse_or())
    assert pos == len(tokens), f'Unparsed tokens: {tokens[pos:]}'
    return result


def assert_no_run_interpolation(doc: dict, label: str = 'workflow') -> None:
    """Block any `${{ ... }}` interpolation (needs/steps/inputs/github.event/secrets) inside `run:`."""
    interpolation = re.compile(r'\$\{\{')
    for scope, step in _iter_steps(doc):
        run_script = step.get('run')
        if isinstance(run_script, str):
            assert not interpolation.search(run_script), (
                f'{label} ({scope}/{step.get("name")}): run 본문에 표현식 직접 보간 금지'
            )


def assert_secret_boundaries(release: dict, *, actions_texts: dict[str, str] = ()) -> None:
    """Enforce zero signing secrets at workflow/job env and minimal step-level scoping only."""
    top_env = json.dumps(release.get('env') or {})
    for secret in SIGNING_SECRETS:
        assert secret not in top_env, f'워크플로 수준 env에 {secret} 노출 금지'

    jobs = release['jobs']
    for job_id, job in jobs.items():
        job_env = json.dumps(job.get('env') or {})
        for secret in SIGNING_SECRETS:
            assert secret not in job_env, f'잡 수준 env({job_id})에 {secret} 노출 금지'
        if job_id != 'build-and-release':
            job_dump = yaml.safe_dump(job, allow_unicode=True)
            for secret in SIGNING_SECRETS:
                assert secret not in job_dump, f'{job_id} 잡에 {secret} 참조 금지'

    for name, text in dict(actions_texts).items():
        for secret in SIGNING_SECRETS:
            assert secret not in text, f'{name}에 {secret} 참조 금지'

    steps = jobs['build-and-release']['steps']
    pem_steps = []
    pw_steps = []
    for step in steps:
        env_text = json.dumps(step.get('env') or {})
        run_text = step.get('run') or ''
        assert 'secrets.' not in run_text
        if 'UPDATE_SIGNING_KEY_PEM' in env_text:
            assert 'prepare-key' in run_text, f'UPDATE_SIGNING_KEY_PEM은 prepare-key 스텝에만 허용: {step.get("name")}'
            pem_steps.append(step['name'])
        if 'UPDATE_SIGNING_PASSWORD' in env_text:
            assert ('release_metadata.py preflight' in run_text or "'sign'" in run_text), (
                f'UPDATE_SIGNING_PASSWORD는 preflight/sign 스텝에만 허용: {step.get("name")}'
            )
            pw_steps.append(step['name'])

    assert len(pem_steps) == 2, f'사전검증/서명 직전 2개 prepare-key 스텝만 허용: {pem_steps}'
    assert len(pw_steps) == 2, f'preflight/sign 2개 스텝만 허용: {pw_steps}'


def assert_build_job_if_gates(release: dict) -> None:
    """Verify both build-dry-run and build-and-release `if` gates across the full truth table."""
    jobs = release['jobs']
    for job_id, expected_mode in (('build-dry-run', 'dry-run'), ('build-and-release', 'release')):
        expr = jobs[job_id].get('if')
        assert isinstance(expr, str) and expr.strip(), f'{job_id} must define an explicit if gate'
        other_mode = 'release' if expected_mode == 'dry-run' else 'dry-run'
        # Normal success path.
        assert _eval_gha_if(expr, dict(preflight_result='success', test_result='success',
                                       run_tests='true', cancelled=False, mode=expected_mode)) is True
        # Allowed skip when skip_tests=true (run_tests='false').
        assert _eval_gha_if(expr, dict(preflight_result='success', test_result='skipped',
                                       run_tests='false', cancelled=False, mode=expected_mode)) is True
        # Must block every unsafe/bypass combination.
        unsafe_cases = [
            dict(preflight_result='failure', test_result='success', run_tests='true', cancelled=False, mode=expected_mode),
            dict(preflight_result='cancelled', test_result='success', run_tests='true', cancelled=False, mode=expected_mode),
            dict(preflight_result='skipped', test_result='skipped', run_tests='false', cancelled=False, mode=expected_mode),
            dict(preflight_result='success', test_result='failure', run_tests='true', cancelled=False, mode=expected_mode),
            dict(preflight_result='success', test_result='cancelled', run_tests='true', cancelled=False, mode=expected_mode),
            dict(preflight_result='success', test_result='skipped', run_tests='true', cancelled=False, mode=expected_mode),
            dict(preflight_result='success', test_result='success', run_tests='true', cancelled=True, mode=expected_mode),
            dict(preflight_result='success', test_result='success', run_tests='true', cancelled=False, mode=other_mode),
        ]
        for case in unsafe_cases:
            assert _eval_gha_if(expr, case) is False, f'{job_id} gate allowed unsafe case: {case}'


def assert_release_operational_guards(release: dict, build_action: dict) -> None:
    """Verify draft duplicate check (--include-drafts), key wipe before build, and zero-skip installer check."""
    steps = release['jobs']['build-and-release']['steps']
    absent_runs = [s.get('run', '') for s in steps if 'check-release-absent' in (s.get('run') or '')]
    assert len(absent_runs) == 1
    assert '--include-drafts' in absent_runs[0], 'check-release-absent must pass --include-drafts'

    # Signing key must be deleted after preflight BEFORE run-release-build, and again in if: always() after sign.
    preflight_idx = next(i for i, s in enumerate(steps) if 'release_metadata.py preflight' in (s.get('run') or ''))
    build_idx = next(i for i, s in enumerate(steps) if s.get('uses') == './.github/actions/run-release-build')
    sign_idx = next(i for i, s in enumerate(steps) if "'sign'" in (s.get('run') or ''))
    cleanup_indices = [
        i for i, s in enumerate(steps)
        if s.get('if') == 'always()' and 'mvm-keys' in (s.get('run') or '') and 'Remove-Item' in (s.get('run') or '')
    ]
    assert any(preflight_idx < idx < build_idx for idx in cleanup_indices), (
        '사전 검증 직후(빌드 전) 임시 서명 키 삭제 스텝이 필요합니다'
    )
    assert any(idx > sign_idx for idx in cleanup_indices), (
        '서명 직후 if: always() 임시 서명 키 강제 삭제 스텝이 필요합니다'
    )

    build_steps = build_action['runs']['steps']
    patch_test_runs = [s.get('run', '') for s in build_steps if 'test_patch_installer.py' in (s.get('run') or '')]
    assert len(patch_test_runs) == 1
    assert '--junitxml=' in patch_test_runs[0]
    assert 'check-junit-no-skips' in patch_test_runs[0]


@pytest.fixture
def release_tools(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    return (
        importlib.import_module('release_metadata'),
        importlib.import_module('generate_update_key'),
        importlib.import_module('install_inno_setup'),
    )


def test_workflow_yaml_files_parse_and_block_all_run_interpolations():
    for path in WORKFLOW_FILES:
        doc = _load_yaml(path)
        assert isinstance(doc, dict), path
        assert_no_run_interpolation(doc, label=path.name)


@pytest.mark.parametrize('expr', [
    '${{ needs.preflight.outputs.version }}',
    '${{ steps.build.outputs.installer_path }}',
    '${{ inputs.version }}',
    '${{ github.event.release.tag_name }}',
    '${{ secrets.UPDATE_SIGNING_PASSWORD }}',
])
def test_run_interpolation_guard_rejects_dynamic_expressions(expr):
    tampered = _load_yaml(ROOT / '.github/workflows/release.yml')
    tampered['jobs']['preflight']['steps'][1]['run'] += f'\necho {expr}\n'
    with pytest.raises(AssertionError, match='직접 보간 금지'):
        assert_no_run_interpolation(tampered, label='tampered')


def test_release_workflow_permissions_environment_secrets_and_gates():
    release = _load_yaml(ROOT / '.github/workflows/release.yml')
    windows_tests = _load_yaml(ROOT / '.github/workflows/windows-tests.yml')
    setup_action = _load_yaml(ROOT / '.github/actions/setup-windows-build/action.yml')
    build_action = _load_yaml(ROOT / '.github/actions/run-release-build/action.yml')

    release_on = release.get('on') or release.get(True)
    assert release_on['push']['tags'] == ['v*.*.*']
    dispatch_inputs = release_on['workflow_dispatch']['inputs']
    assert dispatch_inputs['dry_run']['default'] is True
    assert dispatch_inputs['skip_tests']['default'] is False

    tests_on = windows_tests.get('on') or windows_tests.get(True)
    assert 'workflow_call' in tests_on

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

    assert_secret_boundaries(
        release,
        actions_texts={
            'setup-windows-build': (ROOT / '.github/actions/setup-windows-build/action.yml').read_text(encoding='utf-8'),
            'run-release-build': (ROOT / '.github/actions/run-release-build/action.yml').read_text(encoding='utf-8'),
        },
    )
    assert_build_job_if_gates(release)
    assert_release_operational_guards(release, build_action)

    release_create_runs = [
        s.get('run', '') for s in jobs['build-and-release']['steps']
        if 'gh release create' in (s.get('run') or '')
    ]
    assert len(release_create_runs) == 1
    assert '--draft' in release_create_runs[0]
    assert '--verify-tag' in release_create_runs[0]

    # Python 패치 버전 단일 원본(.python-version = 3.10.11) 공유 확인.
    assert (ROOT / '.python-version').read_text(encoding='utf-8').strip() == '3.10.11'
    wt_python_step = next(s['with'] for s in windows_tests['jobs']['pytest']['steps']
                          if str(s.get('uses', '')).startswith('actions/setup-python@'))
    rel_python_step = next(s['with'] for s in setup_action['runs']['steps']
                           if str(s.get('uses', '')).startswith('actions/setup-python@'))
    assert wt_python_step.get('python-version-file') == '.python-version'
    assert rel_python_step.get('python-version-file') == '.python-version'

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


@pytest.mark.parametrize('mutation', [
    'workflow_env_secret',
    'job_env_secret',
    'dry_run_secret',
    'if_always_only',
    'if_allow_preflight_failure',
    'if_allow_test_failure',
    'if_allow_cancelled',
    'missing_include_drafts',
    'missing_prebuild_key_cleanup',
    'missing_junit_no_skips',
])
def test_workflow_security_and_gate_validators_catch_regressions(mutation):
    release = copy.deepcopy(_load_yaml(ROOT / '.github/workflows/release.yml'))
    build_action = copy.deepcopy(_load_yaml(ROOT / '.github/actions/run-release-build/action.yml'))

    if mutation == 'workflow_env_secret':
        release['env'] = {'MVM_UPDATE_SIGNING_PASSWORD': '${{ secrets.UPDATE_SIGNING_PASSWORD }}'}
        with pytest.raises(AssertionError):
            assert_secret_boundaries(release)
    elif mutation == 'job_env_secret':
        release['jobs']['build-and-release']['env']['MVM_UPDATE_SIGNING_KEY_PEM'] = '${{ secrets.UPDATE_SIGNING_KEY_PEM }}'
        with pytest.raises(AssertionError):
            assert_secret_boundaries(release)
    elif mutation == 'dry_run_secret':
        release['jobs']['build-dry-run']['env']['MVM_UPDATE_SIGNING_PASSWORD'] = '${{ secrets.UPDATE_SIGNING_PASSWORD }}'
        with pytest.raises(AssertionError):
            assert_secret_boundaries(release)
    elif mutation == 'if_always_only':
        release['jobs']['build-and-release']['if'] = 'always()'
        with pytest.raises(AssertionError):
            assert_build_job_if_gates(release)
    elif mutation == 'if_allow_preflight_failure':
        release['jobs']['build-and-release']['if'] = (
            "always() && !cancelled() && needs.test.result == 'success' && needs.preflight.outputs.mode == 'release'"
        )
        with pytest.raises(AssertionError):
            assert_build_job_if_gates(release)
    elif mutation == 'if_allow_test_failure':
        release['jobs']['build-dry-run']['if'] = (
            "always() && !cancelled() && needs.preflight.result == 'success' && needs.preflight.outputs.mode == 'dry-run'"
        )
        with pytest.raises(AssertionError):
            assert_build_job_if_gates(release)
    elif mutation == 'if_allow_cancelled':
        release['jobs']['build-and-release']['if'] = release['jobs']['build-and-release']['if'].replace('!cancelled() &&', '')
        with pytest.raises(AssertionError):
            assert_build_job_if_gates(release)
    elif mutation == 'missing_include_drafts':
        for step in release['jobs']['build-and-release']['steps']:
            if 'check-release-absent' in (step.get('run') or ''):
                step['run'] = step['run'].replace(' --include-drafts', '')
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, build_action)
    elif mutation == 'missing_prebuild_key_cleanup':
        release['jobs']['build-and-release']['steps'] = [
            s for s in release['jobs']['build-and-release']['steps']
            if s.get('name') != '사전 검증용 임시 서명 키 즉시 삭제'
        ]
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, build_action)
    elif mutation == 'missing_junit_no_skips':
        for step in build_action['runs']['steps']:
            if 'check-junit-no-skips' in (step.get('run') or ''):
                step['run'] = '.venv/Scripts/python.exe -m pytest tests/test_patch_installer.py -q'
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, build_action)


def test_release_ps1_uses_single_source_of_truth_from_release_metadata(release_tools):
    meta, _, _ = release_tools
    script = (ROOT / 'scripts/release.ps1').read_text(encoding='utf-8-sig')
    assert meta.MANIFEST_FILENAME == update_manifest.FILENAME
    assert '$RenameNote' not in script
    assert '$FullInstallNote' not in script
    assert "'notes'" in script
    assert "'checksum'" in script
    assert "'check-python-version'" in script
    assert "'uv.lock'" in script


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


def test_materialize_signing_key_enforces_encryption_acl_and_preserves_existing_dirs(release_tools, monkeypatch):
    meta, keytool, _ = release_tools
    key = Ed25519PrivateKey.generate()
    password = 'ci-test-signing-password'
    plain_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode('ascii')
    encrypted_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(password.encode('utf-8')),
    ).decode('ascii')
    encoded_secret = base64.b64encode(encrypted_pem.encode('ascii')).decode('ascii')

    with tempfile.TemporaryDirectory(prefix='mvm-key-test-') as temp_dir:
        # CI 기본 정책: 암호화되지 않은 평문 키는 파일 작성 전에 즉시 거부한다.
        plain_target = Path(temp_dir) / 'plain-keys' / 'update-ed25519.pem'
        with pytest.raises(ValueError, match='encrypted'):
            keytool.materialize_signing_key(plain_target, plain_pem)
        assert not plain_target.exists()
        assert not plain_target.parent.exists()

        # 새 전용 디렉터리 생성 + ACL 제한 + 로드 검증.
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

        # 이미 존재하는 상위 폴더는 ACL을 절대 덮어쓰지 않는다(restrict 미호출).
        existing_dir = Path(temp_dir) / 'existing-shared'
        existing_dir.mkdir()
        restrict_called = []
        with pytest.raises(ValueError, match='existing dir not private'):
            keytool.materialize_signing_key(
                existing_dir / 'update-ed25519.pem', encoded_secret,
                restrict=lambda p: restrict_called.append(p),
                check_dir=lambda p: (_ for _ in ()).throw(ValueError('existing dir not private')),
            )
        assert restrict_called == []
        assert not (existing_dir / 'update-ed25519.pem').exists()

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

    def ok_api(endpoint, *, optional=False, binary=False, paginate=False):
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

    # workflow_dispatch + dry_run=false on tag ref: 성공 경로(skip_tests 선택 반영).
    for skip_flag, expected_run in (('false', True), ('true', False)):
        dispatch_release = meta.ci_preflight(
            event_name='workflow_dispatch', ref_type='tag', ref_name='v0.10.0',
            dry_run='false', skip_tests=skip_flag, pyproject=pyproject, api=ok_api, run=ok_git,
        )
        assert dispatch_release['mode'] == 'release'
        assert dispatch_release['tag'] == 'v0.10.0'
        assert dispatch_release['run_tests'] is expected_run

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

    # workflow_dispatch dry_run=false는 비태그 ref(브랜치)에서 거부.
    with pytest.raises(ValueError, match='태그'):
        meta.ci_preflight(
            event_name='workflow_dispatch', ref_type='branch', ref_name='main',
            dry_run='false', pyproject=pyproject, api=ok_api, run=ok_git,
        )


def test_check_release_absent_paginates_and_detects_draft_on_later_page(release_tools, monkeypatch):
    meta, _, _ = release_tools
    calls = []

    def api_with_paginated_draft(endpoint, *, optional=False, binary=False, paginate=False):
        calls.append((endpoint, paginate))
        if endpoint.endswith('/releases/tags/v0.10.0'):
            return None
        if '/releases?' in endpoint:
            assert paginate is True
            # gh api --paginate --slurp 형식: 페이지별 배열의 배열.
            return json.dumps([
                [{'tag_name': f'v0.1.{i}', 'draft': False} for i in range(100)],
                [{'tag_name': 'v0.10.0', 'draft': True}],
            ]).encode('utf-8')
        return b'{}'

    assert meta.check_release_absent(RELEASE_REPOSITORY, 'v0.10.0', api=api_with_paginated_draft, include_drafts=False)['absent']
    with pytest.raises(ValueError, match='초안 포함'):
        meta.check_release_absent(RELEASE_REPOSITORY, 'v0.10.0', api=api_with_paginated_draft, include_drafts=True)
    assert any('/releases?' in ep and pag for ep, pag in calls)

    # gh_api(paginate=True)는 실제로 --paginate --slurp 인수를 전달한다.
    captured = []
    monkeypatch.setattr(
        meta.subprocess, 'run',
        lambda cmd, **kw: captured.append(cmd) or subprocess.CompletedProcess(cmd, 0, b'[[]]', b''),
    )
    assert meta.gh_api('repos/owner/repo/releases?per_page=100', paginate=True) == b'[[]]'
    assert '--paginate' in captured[0] and '--slurp' in captured[0]


def test_check_junit_no_skips_and_check_python_version(release_tools, tmp_path):
    meta, _, _ = release_tools

    ok_xml = tmp_path / 'ok.xml'
    ok_xml.write_text('<testsuites><testsuite tests="5" skipped="0" failures="0" errors="0"></testsuite></testsuites>', encoding='utf-8')
    assert meta.check_junit_no_skips(ok_xml) == {'tests': 5, 'skipped': 0, 'failures': 0, 'errors': 0}

    skipped_attr = tmp_path / 'skip-attr.xml'
    skipped_attr.write_text('<testsuite tests="5" skipped="1" failures="0" errors="0"></testsuite>', encoding='utf-8')
    with pytest.raises(ValueError, match='skipped'):
        meta.check_junit_no_skips(skipped_attr)

    skipped_elem = tmp_path / 'skip-elem.xml'
    skipped_elem.write_text('<testsuite tests="1" skipped="0"><testcase><skipped message="no iscc"/></testcase></testsuite>', encoding='utf-8')
    with pytest.raises(ValueError, match='skipped'):
        meta.check_junit_no_skips(skipped_elem)

    empty_xml = tmp_path / 'empty.xml'
    empty_xml.write_text('<testsuite tests="0" skipped="0"></testsuite>', encoding='utf-8')
    with pytest.raises(ValueError, match='no executed tests'):
        meta.check_junit_no_skips(empty_xml)

    py_file = tmp_path / '.python-version'
    py_file.write_text('3.10.11\n', encoding='utf-8')
    assert meta.check_python_version(py_file, actual='3.10.11')['matched'] is True
    with pytest.raises(ValueError, match='3.10.11'):
        meta.check_python_version(py_file, actual='3.10.6')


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

    compiler2 = inno.install(install_dir, cache_dir, urlopen=fake_urlopen, run=fake_run)
    assert compiler2 == compiler
    assert len(downloads) == 1
    assert len(runs) == 1

    bad_install = tmp_path / 'bad-install'
    bad_cache = tmp_path / 'bad-cache'
    with pytest.raises(RuntimeError, match='SHA-256 불일치'):
        inno.install(bad_install, bad_cache, urlopen=lambda *a, **k: io.BytesIO(b'tampered'), run=fake_run)
    assert not list(bad_cache.glob('*.part'))
    assert len(runs) == 1


def test_cache_lock_notice_writes_to_stderr_not_stdout(tmp_path):
    """cache_lock 대기 안내는 stderr로 출력해 install_inno_setup.py 등의 JSON stdout을 오염시키지 않는다."""
    script = ROOT / 'scripts/install_libmpv.py'
    cache = tmp_path / 'cache'
    cache.mkdir()
    owner_code = '''
import runpy, sys, time
from pathlib import Path
m = runpy.run_path(sys.argv[1])
cache = Path(sys.argv[2])
with m['cache_lock'](cache, name='test.exe'):
    (cache / 'ready').touch()
    while not (cache / 'release').exists():
        time.sleep(0.02)
'''
    waiter_code = '''
import runpy, sys
from pathlib import Path
m = runpy.run_path(sys.argv[1])
try:
    with m['cache_lock'](Path(sys.argv[2]), timeout=0.15, name='test.exe'):
        pass
except TimeoutError:
    pass
'''
    owner = subprocess.Popen([sys.executable, '-c', owner_code, str(script), str(cache)])
    try:
        deadline = time.monotonic() + 15
        while not (cache / 'ready').exists() and owner.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (cache / 'ready').exists()
        waiter = subprocess.run(
            [sys.executable, '-c', waiter_code, str(script), str(cache)],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15,
        )
        assert waiter.stdout == ''
        assert '잠금 해제를 기다립니다' in waiter.stderr
    finally:
        (cache / 'release').touch()
        owner.wait(timeout=15)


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
