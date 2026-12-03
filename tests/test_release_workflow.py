"""GitHub Actions 릴리스 워크플로우·보안 경계·공유 메타데이터·서명 키 준비·Inno Setup 설치 회귀 검증."""

import base64
import copy
import hashlib
import importlib
import io
import json
import locale
import os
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
ALL_GHA_FILES = tuple(sorted((ROOT / '.github/workflows').glob('*.yml'))) + tuple(
    sorted((ROOT / '.github/actions').glob('*/action.yml'))
)
RELEASE_GHA_FILES = (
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


def _strip_pwsh_comments(script: str) -> str:
    """Strip PowerShell block (<# ... #>) and line (# ...) comments outside quotes."""
    no_block = re.sub(r'<#.*?#>', '', script, flags=re.DOTALL)
    cleaned_lines = []
    for line in no_block.splitlines():
        in_single = False
        in_double = False
        escaped = False
        out = []
        for ch in line:
            if escaped:
                out.append(ch)
                escaped = False
                continue
            if ch == '`' and in_double:
                out.append(ch)
                escaped = True
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
                out.append(ch)
                continue
            if ch == '"' and not in_single:
                in_double = not in_double
                out.append(ch)
                continue
            if ch == '#' and not in_single and not in_double:
                break
            out.append(ch)
        stripped = ''.join(out).strip()
        if stripped:
            cleaned_lines.append(stripped)
    return '\n'.join(cleaned_lines)


def _eval_gha_if(expr: str, ctx: dict) -> bool:
    """Evaluate a GitHub Actions job-level `if` expression including implicit `success()` rules."""
    tokens = re.findall(
        r"&&|\|\||==|!=|[!()]|'[^']*'|[A-Za-z_][A-Za-z0-9_.\-]*\(\)|[A-Za-z_][A-Za-z0-9_.\-]*",
        expr,
    )
    has_status_fn = any(tok in ('always()', 'failure()', 'cancelled()', 'success()') for tok in tokens)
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
        if tok == 'failure()':
            return ctx['preflight_result'] == 'failure' or ctx['test_result'] == 'failure'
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
    if not has_status_fn:
        # GitHub Actions wraps job `if` without status-check functions in implicit `success() && (...)`.
        upstream_ok = (ctx['preflight_result'] == 'success' and ctx['test_result'] == 'success'
                       and not ctx['cancelled'])
        return upstream_ok and result
    return result


def _walk_yaml_nodes(node, trail=()):
    """Recursively yield `(path_tuple, value)` for every key/value in a YAML object."""
    if isinstance(node, dict):
        for key, value in node.items():
            key_str = str(key)
            yield (trail + (key_str,), value)
            yield from _walk_yaml_nodes(value, trail + (key_str,))
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            yield from _walk_yaml_nodes(item, trail + (f'[{idx}]',))


def assert_no_run_interpolation(doc: dict, label: str = 'workflow') -> None:
    """Block any `${{ ... }}` interpolation (needs/steps/inputs/github.event/secrets) inside `run:`."""
    interpolation = re.compile(r'\$\{\{')
    for scope, step in _iter_steps(doc):
        run_script = step.get('run')
        if isinstance(run_script, str):
            assert not interpolation.search(run_script), (
                f'{label} ({scope}/{step.get("name")}): run 본문에 표현식 직접 보간 금지'
            )


def assert_all_workflows_secret_boundaries(docs_by_name: dict[str, dict]) -> None:
    """Recursively enforce secret allowlists across every GitHub workflow and composite action."""
    allowed_release_secret_paths = {
        # release.yml step-level env ONLY (never workflow/job env, never with:, never run:).
        ('release.yml', 'preflight', 'check', 'GH_TOKEN', 'GITHUB_TOKEN'),
        ('release.yml', 'build-dry-run', 'previous', 'GH_TOKEN', 'GITHUB_TOKEN'),
        ('release.yml', 'build-and-release', '동일 태그 초안·정식 Release 중복 확인', 'GH_TOKEN', 'GITHUB_TOKEN'),
        ('release.yml', 'build-and-release', 'preflight_key', 'MVM_UPDATE_SIGNING_KEY_PEM', 'UPDATE_SIGNING_KEY_PEM'),
        ('release.yml', 'build-and-release', '서명 키 사전 검증 (앱 공개 키 일치)', 'MVM_UPDATE_SIGNING_PASSWORD', 'UPDATE_SIGNING_PASSWORD'),
        ('release.yml', 'build-and-release', 'previous', 'GH_TOKEN', 'GITHUB_TOKEN'),
        ('release.yml', 'build-and-release', 'signing_key', 'MVM_UPDATE_SIGNING_KEY_PEM', 'UPDATE_SIGNING_KEY_PEM'),
        ('release.yml', 'build-and-release', 'sign', 'MVM_UPDATE_SIGNING_PASSWORD', 'UPDATE_SIGNING_PASSWORD'),
        ('release.yml', 'build-and-release', 'Draft GitHub Release 생성', 'GH_TOKEN', 'GITHUB_TOKEN'),
    }
    secret_expr_re = re.compile(r'secrets\.([A-Za-z0-9_]+)')
    tojson_secrets_re = re.compile(r'toJSON\s*\(\s*secrets\s*\)', re.IGNORECASE)

    found_release_secret_paths = set()
    for filename, doc in docs_by_name.items():
        for trail, value in _walk_yaml_nodes(doc):
            if trail and trail[-1] == 'secrets' and value == 'inherit':
                raise AssertionError(f'{filename} {trail}: secrets: inherit 금지')
            if not isinstance(value, str):
                continue
            if tojson_secrets_re.search(value):
                raise AssertionError(f'{filename} {trail}: toJSON(secrets) 금지')
            matches = secret_expr_re.findall(value)
            if not matches:
                continue
            for secret_name in matches:
                if secret_name in SIGNING_SECRETS and filename != 'release.yml':
                    raise AssertionError(f'{filename} {trail}: 서명 시크릿({secret_name}) 노출 금지')
                if filename in ('release.yml', 'windows-tests.yml', 'setup-windows-build/action.yml',
                                'run-release-build/action.yml'):
                    # Must ONLY appear inside jobs.<job>.steps[i].env.<VAR> of release.yml.
                    if 'with' in trail:
                        raise AssertionError(f'{filename} {trail}: with:를 통한 시크릿({secret_name}) 전달 금지')
                    if 'run' in trail:
                        raise AssertionError(f'{filename} {trail}: run: 본문에 시크릿({secret_name}) 참조 금지')
                    if len(trail) != 6 or trail[0] != 'jobs' or trail[2] != 'steps' or trail[4] != 'env':
                        raise AssertionError(f'{filename} {trail}: 워크플로/잡 수준 env 시크릿({secret_name}) 노출 금지')
                    job_id = trail[1]
                    step_idx = int(trail[3].strip('[]'))
                    step = doc['jobs'][job_id]['steps'][step_idx]
                    step_key = step.get('id') or step.get('name')
                    var_name = trail[5]
                    record = (filename, job_id, step_key, var_name, secret_name)
                    if record not in allowed_release_secret_paths:
                        raise AssertionError(f'{filename} {trail}: 허용되지 않은 시크릿 위치 {record}')
                    found_release_secret_paths.add(record)

    if 'release.yml' in docs_by_name:
        assert found_release_secret_paths == allowed_release_secret_paths, (
            f'기대한 시크릿 스코프와 불일치: missing={allowed_release_secret_paths - found_release_secret_paths}'
        )


def assert_build_job_if_gates(release: dict) -> None:
    """Verify test.if, needs lists, and build-dry-run/build-and-release `if` gates."""
    jobs = release['jobs']
    assert jobs['test'].get('needs') == ['preflight']
    assert jobs['test'].get('if') == "needs.preflight.outputs.run_tests == 'true'"
    assert jobs['build-dry-run'].get('needs') == ['preflight', 'test']
    assert jobs['build-and-release'].get('needs') == ['preflight', 'test']

    for job_id, expected_mode in (('build-dry-run', 'dry-run'), ('build-and-release', 'release')):
        expr = jobs[job_id].get('if')
        assert isinstance(expr, str) and expr.strip(), f'{job_id} must define an explicit if gate'
        assert 'always()' in expr, f'{job_id} if 조건에 always()가 명시되어야 합니다'
        other_mode = 'release' if expected_mode == 'dry-run' else 'dry-run'
        assert _eval_gha_if(expr, dict(preflight_result='success', test_result='success',
                                       run_tests='true', cancelled=False, mode=expected_mode)) is True
        assert _eval_gha_if(expr, dict(preflight_result='success', test_result='skipped',
                                       run_tests='false', cancelled=False, mode=expected_mode)) is True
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


def _has_active_key_cleanup(step: dict) -> bool:
    if step.get('if') != 'always()':
        return False
    active = _strip_pwsh_comments(step.get('run') or '')
    has_key_dir = bool(re.search(r"\$KeyDir\s*=\s*Join-Path\s+\$env:RUNNER_TEMP\s+'mvm-keys'", active))
    has_remove = bool(re.search(r'Remove-Item\s+-LiteralPath\s+\$KeyDir\s+-Recurse\s+-Force', active))
    return has_key_dir and has_remove


def assert_release_operational_guards(release: dict, setup_action: dict, build_action: dict) -> None:
    """Verify strict step ordering, uncommented security commands, and zero continue-on-error."""
    for label, doc in (('release.yml', release), ('setup-windows-build', setup_action),
                       ('run-release-build', build_action)):
        for scope, step in _iter_steps(doc):
            coe = step.get('continue-on-error')
            assert coe in (None, False, 'false'), f'{label} ({scope}/{step.get("name")}): continue-on-error 금지'

    steps = release['jobs']['build-and-release']['steps']

    def find_step_index(predicate, description):
        matches = [i for i, s in enumerate(steps) if predicate(s)]
        assert len(matches) == 1, f'{description}: expected 1 step, found {matches}'
        return matches[0]

    setup_idx = find_step_index(lambda s: s.get('uses') == './.github/actions/setup-windows-build', 'setup')
    absent_idx = find_step_index(
        lambda s: 'check-release-absent' in _strip_pwsh_comments(s.get('run') or ''), 'check-release-absent'
    )
    preflight_key_idx = find_step_index(
        lambda s: s.get('id') == 'preflight_key' and 'prepare-key' in _strip_pwsh_comments(s.get('run') or ''),
        'preflight_key',
    )
    preflight_idx = find_step_index(
        lambda s: 'release_metadata.py preflight' in _strip_pwsh_comments(s.get('run') or ''), 'preflight'
    )
    previous_idx = find_step_index(
        lambda s: s.get('id') == 'previous' and 'release_metadata.py previous' in _strip_pwsh_comments(s.get('run') or ''),
        'previous',
    )
    build_idx = find_step_index(lambda s: s.get('uses') == './.github/actions/run-release-build', 'build')
    signing_key_idx = find_step_index(
        lambda s: s.get('id') == 'signing_key' and 'prepare-key' in _strip_pwsh_comments(s.get('run') or ''),
        'signing_key',
    )
    sign_idx = find_step_index(
        lambda s: s.get('id') == 'sign' and "'sign'" in _strip_pwsh_comments(s.get('run') or ''), 'sign'
    )
    upload_idx = find_step_index(
        lambda s: str(s.get('uses', '')).startswith('actions/upload-artifact@'), 'upload-artifact'
    )
    create_idx = find_step_index(
        lambda s: 'gh release create' in _strip_pwsh_comments(s.get('run') or ''), 'gh release create'
    )

    cleanup_indices = [i for i, s in enumerate(steps) if _has_active_key_cleanup(s)]
    prebuild_cleanups = [i for i in cleanup_indices if preflight_idx < i < build_idx]
    postsign_cleanups = [i for i in cleanup_indices if sign_idx < i < create_idx]
    assert len(prebuild_cleanups) == 1, '사전 검증 직후(빌드 전) 활성 mvm-keys 삭제 스텝 필요'
    assert len(postsign_cleanups) == 1, '서명 직후 활성 mvm-keys 삭제 스텝 필요'

    # 엄격한 단계 순서 강제: 서명용 키 준비는 반드시 build 이후에만 실행.
    order = [
        setup_idx, absent_idx, preflight_key_idx, preflight_idx, prebuild_cleanups[0],
        previous_idx, build_idx, signing_key_idx, sign_idx, postsign_cleanups[0], upload_idx, create_idx,
    ]
    assert order == sorted(order) and len(set(order)) == len(order), f'build-and-release 스텝 순서 위반: {order}'

    # 주석 제거 후 활성 --include-drafts 인자 확인.
    absent_active = _strip_pwsh_comments(steps[absent_idx].get('run') or '')
    assert re.search(r'check-release-absent\b.*--include-drafts\b', absent_active), (
        'check-release-absent 활성 명령에 --include-drafts 누락'
    )

    # 주석 제거 후 활성 --draft --verify-tag 확인.
    create_active = _strip_pwsh_comments(steps[create_idx].get('run') or '')
    assert '--draft' in create_active and '--verify-tag' in create_active

    # setup-windows-build에서 CI Python 빌드 시그니처 검증 확인.
    setup_active = '\n'.join(_strip_pwsh_comments(s.get('run') or '') for s in setup_action['runs']['steps'])
    assert 'release_metadata.py check-python-version' in setup_active

    # run-release-build에서 주석 제거 후 활성 junitxml + check-junit-no-skips 확인.
    build_steps = build_action['runs']['steps']
    patch_steps = [s for s in build_steps if 'test_patch_installer.py' in _strip_pwsh_comments(s.get('run') or '')]
    assert len(patch_steps) == 1
    patch_active = _strip_pwsh_comments(patch_steps[0].get('run') or '')
    assert re.search(r'pytest\s+tests/test_patch_installer\.py\b.*--junitxml=', patch_active)
    assert re.search(r'release_metadata\.py\s+check-junit-no-skips\s+--junit\b', patch_active)


@pytest.fixture
def release_tools(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    return (
        importlib.import_module('release_metadata'),
        importlib.import_module('generate_update_key'),
        importlib.import_module('install_inno_setup'),
    )


def _all_gha_docs() -> dict[str, dict]:
    docs = {}
    for path in ALL_GHA_FILES:
        rel = path.relative_to(ROOT / '.github').as_posix()
        key = rel.split('/', 1)[1] if rel.startswith('workflows/') else rel.split('/', 1)[1]
        docs[key] = _load_yaml(path)
    return docs


def test_workflow_yaml_files_parse_and_block_all_run_interpolations():
    for path in RELEASE_GHA_FILES:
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
    docs = _all_gha_docs()
    release = docs['release.yml']
    windows_tests = docs['windows-tests.yml']
    setup_action = docs['setup-windows-build/action.yml']
    build_action = docs['run-release-build/action.yml']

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

    assert_all_workflows_secret_boundaries(docs)
    assert_build_job_if_gates(release)
    assert_release_operational_guards(release, setup_action, build_action)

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
    'job_env_gh_token',
    'tojson_secrets',
    'step_with_secret',
    'secrets_inherit',
    'signing_secret_in_windows_tests',
    'dry_run_secret',
    'if_always_only',
    'if_drop_always',
    'if_drop_status_fns_implicit_success',
    'if_allow_preflight_failure',
    'if_allow_test_failure',
    'if_allow_cancelled',
    'tamper_test_if',
    'drop_test_from_needs',
    'move_signing_key_before_build',
    'comment_out_remove_item',
    'wrong_cleanup_dir',
    'comment_out_include_drafts',
    'comment_out_junit_no_skips',
    'continue_on_error_true',
])
def test_workflow_security_and_gate_validators_catch_regressions(mutation):
    docs = copy.deepcopy(_all_gha_docs())
    release = docs['release.yml']
    setup_action = docs['setup-windows-build/action.yml']
    build_action = docs['run-release-build/action.yml']

    if mutation == 'workflow_env_secret':
        release['env'] = {'MVM_UPDATE_SIGNING_PASSWORD': '${{ secrets.UPDATE_SIGNING_PASSWORD }}'}
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'job_env_secret':
        release['jobs']['build-and-release']['env']['MVM_UPDATE_SIGNING_KEY_PEM'] = '${{ secrets.UPDATE_SIGNING_KEY_PEM }}'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'job_env_gh_token':
        release['jobs']['build-and-release']['env']['GH_TOKEN'] = '${{ secrets.GITHUB_TOKEN }}'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'tojson_secrets':
        release['jobs']['preflight']['env'] = {'DUMP': '${{ toJSON(secrets) }}'}
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'step_with_secret':
        release['jobs']['build-and-release']['steps'][7]['with']['token'] = '${{ secrets.UPDATE_SIGNING_PASSWORD }}'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'secrets_inherit':
        release['jobs']['test']['secrets'] = 'inherit'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'signing_secret_in_windows_tests':
        docs['windows-tests.yml']['jobs']['pytest']['env']['LEAK'] = '${{ secrets.UPDATE_SIGNING_KEY_PEM }}'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'dry_run_secret':
        release['jobs']['build-dry-run']['env']['MVM_UPDATE_SIGNING_PASSWORD'] = '${{ secrets.UPDATE_SIGNING_PASSWORD }}'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'if_always_only':
        release['jobs']['build-and-release']['if'] = 'always()'
        with pytest.raises(AssertionError):
            assert_build_job_if_gates(release)
    elif mutation == 'if_drop_always':
        release['jobs']['build-and-release']['if'] = release['jobs']['build-and-release']['if'].replace('always() &&', '')
        with pytest.raises(AssertionError):
            assert_build_job_if_gates(release)
    elif mutation == 'if_drop_status_fns_implicit_success':
        expr = (
            "needs.preflight.result == 'success' && "
            "(needs.test.result == 'success' || (needs.test.result == 'skipped' && needs.preflight.outputs.run_tests != 'true')) && "
            "needs.preflight.outputs.mode == 'release'"
        )
        # 암묵적 success() 때문에 test가 skipped이면 False로 평가되어야 한다.
        assert _eval_gha_if(expr, dict(preflight_result='success', test_result='skipped',
                                       run_tests='false', cancelled=False, mode='release')) is False
        release['jobs']['build-and-release']['if'] = expr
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
    elif mutation == 'tamper_test_if':
        release['jobs']['test']['if'] = 'false'
        with pytest.raises(AssertionError):
            assert_build_job_if_gates(release)
    elif mutation == 'drop_test_from_needs':
        release['jobs']['build-and-release']['needs'] = ['preflight']
        with pytest.raises(AssertionError):
            assert_build_job_if_gates(release)
    elif mutation == 'move_signing_key_before_build':
        steps = release['jobs']['build-and-release']['steps']
        sk_idx = next(i for i, s in enumerate(steps) if s.get('id') == 'signing_key')
        b_idx = next(i for i, s in enumerate(steps) if s.get('uses') == './.github/actions/run-release-build')
        sk = steps.pop(sk_idx)
        steps.insert(b_idx, sk)
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, setup_action, build_action)
    elif mutation == 'comment_out_remove_item':
        for step in release['jobs']['build-and-release']['steps']:
            if step.get('name') == '사전 검증용 임시 서명 키 즉시 삭제':
                step['run'] = step['run'].replace('Remove-Item', '# Remove-Item')
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, setup_action, build_action)
    elif mutation == 'wrong_cleanup_dir':
        for step in release['jobs']['build-and-release']['steps']:
            if step.get('name') == '사전 검증용 임시 서명 키 즉시 삭제':
                step['run'] = step['run'].replace("'mvm-keys'", "'other-dir'")
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, setup_action, build_action)
    elif mutation == 'comment_out_include_drafts':
        for step in release['jobs']['build-and-release']['steps']:
            if 'check-release-absent' in (step.get('run') or ''):
                step['run'] = step['run'].replace(' --include-drafts', ' # --include-drafts')
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, setup_action, build_action)
    elif mutation == 'comment_out_junit_no_skips':
        for step in build_action['runs']['steps']:
            if 'check-junit-no-skips' in (step.get('run') or ''):
                step['run'] = step['run'].replace('.venv/Scripts/python.exe -X utf8 scripts/release_metadata.py check-junit-no-skips',
                                                  '# .venv/Scripts/python.exe -X utf8 scripts/release_metadata.py check-junit-no-skips')
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, setup_action, build_action)
    elif mutation == 'continue_on_error_true':
        release['jobs']['build-and-release']['steps'][2]['continue-on-error'] = True
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, setup_action, build_action)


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


def test_materialize_signing_key_enforces_crypto_encryption_acl_and_cli_rejection(release_tools, monkeypatch):
    meta, keytool, _ = release_tools
    key = Ed25519PrivateKey.generate()
    password = 'ci-test-signing-password'
    plain_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode('ascii')
    fake_encrypted_header_plain_body = plain_pem.replace('PRIVATE KEY', 'ENCRYPTED PRIVATE KEY')
    fake_encrypted_garbage = (
        '-----BEGIN ENCRYPTED PRIVATE KEY-----\n'
        + base64.b64encode(b'not-a-valid-der-encrypted-key').decode('ascii') + '\n'
        + '-----END ENCRYPTED PRIVATE KEY-----\n'
    )
    encrypted_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(password.encode('utf-8')),
    ).decode('ascii')
    encoded_secret = base64.b64encode(encrypted_pem.encode('ascii')).decode('ascii')

    with tempfile.TemporaryDirectory(prefix='mvm-key-test-') as temp_dir:
        # 평문 키, 위장 헤더 평문 키, 손상 DER 키는 모두 디스크 기록 전 거부한다.
        for label, bad_pem in (
            ('plain', plain_pem),
            ('fake-header', fake_encrypted_header_plain_body),
            ('garbage-der', fake_encrypted_garbage),
        ):
            target = Path(temp_dir) / f'bad-{label}' / 'update-ed25519.pem'
            with pytest.raises(ValueError):
                keytool.materialize_signing_key(target, bad_pem)
            assert not target.exists()
            assert not target.parent.exists()

        # release_metadata.py prepare-key CLI 진입점 자체가 평문 키를 거부하는지 검증.
        cli_plain_target = Path(temp_dir) / 'cli-plain' / 'update-ed25519.pem'
        monkeypatch.setenv(keytool.KEY_PEM_ENV, plain_pem)
        with pytest.raises(SystemExit) as exc_info:
            meta.main(['prepare-key', '--private-key', str(cli_plain_target)])
        assert exc_info.value.code != 0
        assert not cli_plain_target.exists()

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

    result = meta.ci_preflight(
        event_name='push', ref_type='tag', ref_name='v0.10.0', dry_run='true', skip_tests='true',
        pyproject=pyproject, api=ok_api, run=ok_git,
    )
    assert result == {
        'mode': 'release', 'version': '0.10.0', 'tag': 'v0.10.0',
        'repository': RELEASE_REPOSITORY, 'run_tests': True, 'project_version': '0.10.0',
    }

    for skip_flag, expected_run in (('false', True), ('true', False)):
        dispatch_release = meta.ci_preflight(
            event_name='workflow_dispatch', ref_type='tag', ref_name='v0.10.0',
            dry_run='false', skip_tests=skip_flag, pyproject=pyproject, api=ok_api, run=ok_git,
        )
        assert dispatch_release['mode'] == 'release'
        assert dispatch_release['tag'] == 'v0.10.0'
        assert dispatch_release['run_tests'] is expected_run

    with pytest.raises(ValueError, match='pyproject.toml'):
        meta.ci_preflight(
            event_name='push', ref_type='tag', ref_name='v0.11.0',
            pyproject=pyproject, api=ok_api, run=ok_git,
        )

    for bad_tag in ('v0.10', 'v01.10.0', 'v0.10.0-rc1', '0.10.0'):
        with pytest.raises(ValueError):
            meta.ci_preflight(
                event_name='push', ref_type='tag', ref_name=bad_tag,
                pyproject=pyproject, api=ok_api, run=ok_git,
            )

    with pytest.raises(ValueError, match='조상'):
        meta.ci_preflight(
            event_name='push', ref_type='tag', ref_name='v0.10.0',
            pyproject=pyproject, api=ok_api, run=not_ancestor_git,
        )

    with pytest.raises(ValueError, match='이미 있는 Release'):
        meta.ci_preflight(
            event_name='push', ref_type='tag', ref_name='v0.10.0',
            pyproject=pyproject, api=lambda endpoint, **kw: b'{"id": 1}', run=ok_git,
        )

    dry = meta.ci_preflight(
        event_name='workflow_dispatch', ref_type='branch', ref_name='main',
        dry_run='true', skip_tests='true', pyproject=pyproject, api=ok_api, run=not_ancestor_git,
    )
    assert dry['mode'] == 'dry-run'
    assert dry['version'] == '0.10.0'
    assert dry['run_tests'] is False

    with pytest.raises(ValueError, match='태그'):
        meta.ci_preflight(
            event_name='workflow_dispatch', ref_type='branch', ref_name='main',
            dry_run='false', pyproject=pyproject, api=ok_api, run=ok_git,
        )


def test_check_release_absent_paginates_validates_json_and_handles_nonzero_exit(release_tools, monkeypatch):
    meta, _, _ = release_tools
    calls = []

    def api_with_paginated_draft(endpoint, *, optional=False, binary=False, paginate=False):
        calls.append((endpoint, paginate))
        if endpoint.endswith('/releases/tags/v0.10.0'):
            return None
        if '/releases?' in endpoint:
            assert paginate is True
            return json.dumps([
                [{'tag_name': f'v0.1.{i}', 'draft': False} for i in range(100)],
                [{'tag_name': 'v0.10.0', 'draft': True}],
            ]).encode('utf-8')
        return b'{}'

    assert meta.check_release_absent(RELEASE_REPOSITORY, 'v0.10.0', api=api_with_paginated_draft, include_drafts=False)['absent']
    with pytest.raises(ValueError, match='초안 포함'):
        meta.check_release_absent(RELEASE_REPOSITORY, 'v0.10.0', api=api_with_paginated_draft, include_drafts=True)
    assert any('/releases?' in ep and pag for ep, pag in calls)

    # 비정상 최상위/원소 JSON 응답은 명확히 오류로 차단한다.
    for malformed in (b'{}', b'"not-a-list"', b'[123]', b'[[123]]'):
        def bad_api(endpoint, *, optional=False, binary=False, paginate=False, payload=malformed):
            if endpoint.endswith('/releases/tags/v0.10.0'):
                return None
            if '/releases?' in endpoint:
                return payload
            return b'{}'
        with pytest.raises(ValueError, match='Invalid GitHub releases'):
            meta.check_release_absent(RELEASE_REPOSITORY, 'v0.10.0', api=bad_api, include_drafts=True)

    # gh_api(paginate=True) 성공 및 비영 종료 코드 실패 처리 검증.
    captured = []
    monkeypatch.setattr(
        meta.subprocess, 'run',
        lambda cmd, **kw: captured.append(cmd) or subprocess.CompletedProcess(cmd, 0, b'[[]]', b''),
    )
    assert meta.gh_api('repos/owner/repo/releases?per_page=100', paginate=True) == b'[[]]'
    assert '--paginate' in captured[0] and '--slurp' in captured[0]

    monkeypatch.setattr(
        meta.subprocess, 'run',
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, b'[]', b'HTTP 500'),
    )
    with pytest.raises(ValueError, match='lookup failed'):
        meta.gh_api('repos/owner/repo/releases?per_page=100', paginate=True)


def test_check_junit_no_skips_and_python_build_signature_verification(release_tools, tmp_path):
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
    official_sig = '3.10.11 (tags/v3.10.11:7d4cc5a, Apr  5 2023, 00:08:17) [MSC v.1929 64 bit (AMD64)]'
    uv_managed_sig = '3.10.11 (main, May  7 2023, 19:06:10) [MSC v.1929 64 bit (AMD64)]'

    matched = meta.check_python_version(py_file, actual='3.10.11', sys_version=official_sig)
    assert matched['matched'] is True and matched['ci_build_matched'] is True

    # uv 관리 3.10.11은 CI 공식 python.org 빌드와 지문이 갈리므로 기본 차단한다.
    with pytest.raises(ValueError, match='tags/v3.10.11:7d4cc5a'):
        meta.check_python_version(py_file, actual='3.10.11', sys_version=uv_managed_sig)

    # 비상 전체 설치 전용 opt-in 플래그가 있을 때만 허용하며 ci_build_matched=False를 보고한다.
    override = meta.check_python_version(
        py_file, actual='3.10.11', sys_version=uv_managed_sig, allow_non_ci_build=True,
    )
    assert override['matched'] is True and override['ci_build_matched'] is False

    # 패치 버전 자체가 다르면 opt-in으로도 허용하지 않는다.
    with pytest.raises(ValueError, match='3.10.11'):
        meta.check_python_version(py_file, actual='3.10.6', sys_version='3.10.6', allow_non_ci_build=True)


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


@pytest.mark.parametrize('mode', ['utf8-flag', 'default-locale', 'cp1252-strict', 'cp1252-default'])
def test_cache_lock_notice_writes_to_stderr_not_stdout(tmp_path, mode):
    """PYTHONUTF8 없는 기본 Windows(cp949/cp1252) 포함 모든 인코딩에서 stderr로 안전하게 출력하고 stdout을 비운다."""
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
if len(sys.argv) > 3 and sys.argv[3] == 'strict':
    sys.stderr.reconfigure(encoding='cp1252', errors='strict')
m = runpy.run_path(sys.argv[1])
try:
    with m['cache_lock'](Path(sys.argv[2]), timeout=0.15, name='test.exe'):
        pass
except TimeoutError:
    pass
'''
    clean_env = {k: v for k, v in os.environ.items() if k.upper() not in ('PYTHONUTF8', 'PYTHONIOENCODING')}
    cmd = [sys.executable]
    if mode == 'utf8-flag':
        cmd += ['-X', 'utf8']
    elif mode == 'cp1252-default':
        clean_env['PYTHONIOENCODING'] = 'cp1252'
    cmd += ['-c', waiter_code, str(script), str(cache)]
    if mode == 'cp1252-strict':
        cmd.append('strict')

    owner = subprocess.Popen([sys.executable, '-c', owner_code, str(script), str(cache)], env=clean_env)
    try:
        deadline = time.monotonic() + 15
        while not (cache / 'ready').exists() and owner.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (cache / 'ready').exists()
        waiter = subprocess.run(cmd, env=clean_env, capture_output=True, timeout=15)
        assert waiter.returncode == 0, waiter.stderr
        assert waiter.stdout == b''
        if mode in ('utf8-flag', 'cp1252-strict'):
            decoded = waiter.stderr.decode('utf-8')
            assert '잠금 해제를 기다립니다' in decoded
        elif mode == 'cp1252-default':
            decoded = waiter.stderr.decode('ascii')
            assert 'test.exe' in decoded and r'\uc7a0\uae08' in decoded
        else:
            try:
                decoded = waiter.stderr.decode('utf-8')
            except UnicodeDecodeError:
                decoded = waiter.stderr.decode(locale.getpreferredencoding(False))
            assert '잠금 해제를 기다립니다' in decoded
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
