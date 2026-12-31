"""GitHub Actions 릴리스 워크플로우·보안 경계·공유 메타데이터·서명 키 준비·Inno Setup 설치 회귀 검증."""

import base64
import copy
import hashlib
import importlib
import io
import json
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
ALL_GHA_FILES = tuple(sorted(
    p for base in (ROOT / '.github/workflows', ROOT / '.github/actions')
    if base.exists()
    for p in (*base.rglob('*.yml'), *base.rglob('*.yaml'))
))
RELEASE_GHA_FILES = (
    ROOT / '.github/workflows/release.yml',
    ROOT / '.github/workflows/release-start.yml',
    ROOT / '.github/workflows/windows-tests.yml',
    ROOT / '.github/actions/setup-windows-build/action.yml',
    ROOT / '.github/actions/run-release-build/action.yml',
)
SIGNING_SECRETS = {'UPDATE_SIGNING_KEY_PEM', 'UPDATE_SIGNING_PASSWORD'}


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding='utf-8'))


def _iter_steps(doc: dict):
    if 'runs' in doc and isinstance(doc['runs'], dict):
        for step in doc['runs'].get('steps', ()):
            yield ('composite', step)
    for job_id, job in (doc.get('jobs') or {}).items():
        if isinstance(job, dict):
            for step in job.get('steps', ()):
                for inner in step.get('parallel', (step,)):
                    yield (job_id, inner)


def _strip_pwsh_comments(script: str) -> str:
    """Strip PowerShell <# ... #> block comments and # line comments only outside string literals."""
    out = []
    i = 0
    n = len(script)
    in_single = False
    in_double = False
    in_block = False
    in_line = False
    while i < n:
        ch = script[i]
        nxt = script[i + 1] if i + 1 < n else ''
        if in_block:
            if ch == '#' and nxt == '>':
                in_block = False
                i += 2
                continue
            i += 1
            continue
        if in_line:
            if ch == '\n':
                in_line = False
                out.append('\n')
            i += 1
            continue
        if in_single:
            out.append(ch)
            if ch == "'":
                if nxt == "'":
                    out.append(nxt)
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            out.append(ch)
            if ch == '`' and nxt:
                out.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            i += 1
            continue
        if ch == '<' and nxt == '#':
            in_block = True
            i += 2
            continue
        if ch == '#':
            in_line = True
            i += 1
            continue
        out.append(ch)
        i += 1
    lines = [line.strip() for line in ''.join(out).splitlines() if line.strip()]
    return '\n'.join(lines)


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
            'needs.build.result': ctx.get('build_result'),
            'needs.app-check.result': ctx.get('app_check_result'),
            'needs.preflight.outputs.run_tests': ctx['run_tests'],
            'needs.preflight.outputs.mode': ctx['mode'],
        }
        if tok in mapping:
            return mapping[tok]
        raise AssertionError(f'Unsupported expression token: {tok}')

    result = bool(parse_or())
    assert pos == len(tokens), f'Unparsed tokens: {tokens[pos:]}'
    if not has_status_fn:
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


def _extract_secret_refs(text: str) -> list[str]:
    refs = []
    for match in re.finditer(r'\bsecrets\s*\.\s*([A-Za-z0-9_]+)', text, re.IGNORECASE):
        refs.append(match.group(1).upper())
    for match in re.finditer(r"""\bsecrets\s*\[\s*['"]([^'"]+)['"]\s*\]""", text, re.IGNORECASE):
        refs.append(match.group(1).upper())
    if re.search(r'\bgithub\s*\.\s*token\b', text, re.IGNORECASE):
        refs.append('GITHUB_TOKEN')
    return refs


def assert_all_workflows_secret_boundaries(docs_by_name: dict[str, dict]) -> None:
    """Recursively enforce secret allowlists across every GitHub workflow and composite action."""
    allowed_release_secret_paths = {
        ('workflows/release.yml', 'preflight', 'check', 'GH_TOKEN', 'GITHUB_TOKEN'),
        ('workflows/release.yml', 'preflight', 'tested', 'GH_TOKEN', 'GITHUB_TOKEN'),
        ('workflows/release.yml', 'build', 'previous', 'GH_TOKEN', 'GITHUB_TOKEN'),
        ('workflows/release.yml', 'publish', '아직 새 버전인지 다시 확인', 'GH_TOKEN', 'GITHUB_TOKEN'),
        ('workflows/release.yml', 'publish', 'signing_key', 'MVM_UPDATE_SIGNING_KEY_PEM', 'UPDATE_SIGNING_KEY_PEM'),
        ('workflows/release.yml', 'publish', 'sign', 'MVM_UPDATE_SIGNING_PASSWORD', 'UPDATE_SIGNING_PASSWORD'),
        ('workflows/release.yml', 'publish', 'Draft GitHub Release 생성', 'GH_TOKEN', 'GITHUB_TOKEN'),
        ('workflows/release.yml', 'publish', 'Release 공개', 'GH_TOKEN', 'GITHUB_TOKEN'),
    }
    tojson_secrets_re = re.compile(r'\btoJSON\s*\(\s*secrets\s*\)', re.IGNORECASE)
    strictly_checked = {
        'workflows/release.yml',
        'workflows/windows-tests.yml',
        'actions/setup-windows-build/action.yml',
        'actions/run-release-build/action.yml',
    }

    found_release_secret_paths = set()
    for rel_name, doc in docs_by_name.items():
        for trail, value in _walk_yaml_nodes(doc):
            if trail and trail[-1].lower() == 'secrets' and isinstance(value, str) and value.lower() == 'inherit':
                raise AssertionError(f'{rel_name} {trail}: secrets: inherit 금지')
            if not isinstance(value, str):
                continue
            if tojson_secrets_re.search(value):
                raise AssertionError(f'{rel_name} {trail}: toJSON(secrets) 금지')
            refs = _extract_secret_refs(value)
            if not refs:
                continue
            for secret_name in refs:
                if secret_name in SIGNING_SECRETS and rel_name != 'workflows/release.yml':
                    raise AssertionError(f'{rel_name} {trail}: 서명 시크릿({secret_name}) 노출 금지')
                if rel_name in strictly_checked or rel_name.startswith('actions/'):
                    if any(part.lower() == 'with' for part in trail):
                        raise AssertionError(f'{rel_name} {trail}: with:를 통한 시크릿({secret_name}) 전달 금지')
                    if any(part.lower() == 'run' for part in trail):
                        raise AssertionError(f'{rel_name} {trail}: run: 본문에 시크릿({secret_name}) 참조 금지')
                    if len(trail) != 6 or trail[0] != 'jobs' or trail[2] != 'steps' or trail[4] != 'env':
                        raise AssertionError(f'{rel_name} {trail}: 워크플로/잡 수준 env 시크릿({secret_name}) 노출 금지')
                    job_id = trail[1]
                    step_idx = int(trail[3].strip('[]'))
                    step = doc['jobs'][job_id]['steps'][step_idx]
                    step_key = step.get('id') or step.get('name')
                    var_name = trail[5]
                    record = (rel_name, job_id, step_key, var_name, secret_name)
                    if record not in allowed_release_secret_paths:
                        raise AssertionError(f'{rel_name} {trail}: 허용되지 않은 시크릿 위치 {record}')
                    found_release_secret_paths.add(record)

    if 'workflows/release.yml' in docs_by_name:
        assert found_release_secret_paths == allowed_release_secret_paths, (
            f'기대한 시크릿 스코프와 불일치: missing={allowed_release_secret_paths - found_release_secret_paths}'
        )


def assert_build_job_if_gates(release: dict) -> None:
    """빌드는 테스트를 통과했거나 이미 통과한 코드일 때만, 공개는 빌드까지 성공한 실제 릴리스에서만 돈다."""
    jobs = release['jobs']
    assert jobs['test'].get('needs') == ['preflight']
    assert jobs['test'].get('if') == "needs.preflight.outputs.run_tests == 'true'"
    assert jobs['build'].get('needs') == ['preflight', 'test']
    assert jobs['app-check'].get('needs') == ['preflight', 'build']
    assert jobs['publish'].get('needs') == ['preflight', 'build', 'app-check']

    passed = dict(preflight_result='success', test_result='success', build_result='success',
                  app_check_result='success', run_tests='true', cancelled=False, mode='release')
    already_tested = dict(passed, test_result='skipped', run_tests='false')

    def runs(job_id, case):
        return _eval_gha_if(jobs[job_id]['if'], case)

    for case in (passed, already_tested):
        assert runs('build', case) and runs('build', dict(case, mode='dry-run')) and runs('publish', case)
    for unsafe in (dict(passed, preflight_result='failure'), dict(passed, preflight_result='cancelled'),
                   dict(already_tested, preflight_result='skipped'), dict(passed, test_result='failure'),
                   dict(passed, test_result='cancelled'), dict(passed, test_result='skipped'),
                   dict(passed, cancelled=True)):
        assert not runs('build', unsafe), f'build gate allowed unsafe case: {unsafe}'
    for unsafe in (dict(passed, mode='dry-run'), dict(passed, cancelled=True), dict(passed, preflight_result='failure'),
                   *(dict(passed, **{job: result}) for job in ('build_result', 'app_check_result')
                     for result in ('failure', 'cancelled', 'skipped'))):
        assert not runs('publish', unsafe), f'publish gate allowed unsafe case: {unsafe}'


def _has_active_key_cleanup(step: dict) -> bool:
    if step.get('if') != 'always()':
        return False
    active = _strip_pwsh_comments(step.get('run') or '')
    lines = [line.strip() for line in active.splitlines()]
    has_key_dir = any(
        re.fullmatch(r"\$KeyDir\s*=\s*Join-Path\s+\$env:RUNNER_TEMP\s+'mvm-keys'", line)
        for line in lines
    )
    has_remove = any(
        re.fullmatch(r'Remove-Item\s+-LiteralPath\s+\$KeyDir\s+-Recurse\s+-Force', line)
        for line in lines
    )
    return has_key_dir and has_remove


def assert_release_operational_guards(release: dict, windows_tests: dict, setup_action: dict,
                                      build_action: dict) -> None:
    """Verify strict step ordering, uncommented security commands, checkout creds, and zero continue-on-error."""
    for label, doc in (('release.yml', release), ('windows-tests.yml', windows_tests),
                       ('setup-windows-build', setup_action), ('run-release-build', build_action)):
        for job_id, job in (doc.get('jobs') or {}).items():
            if isinstance(job, dict):
                job_coe = job.get('continue-on-error')
                assert job_coe in (None, False, 'false'), f'{label} (job {job_id}): continue-on-error 금지'
        for scope, step in _iter_steps(doc):
            if (
                label == 'windows-tests.yml'
                and scope == 'pytest'
                and str(step.get('uses', '')).startswith('actions/download-artifact@')
                and (step.get('with') or {}).get('pattern') == 'web-build'
            ):
                continue
            coe = step.get('continue-on-error')
            assert coe in (None, False, 'false'), f'{label} ({scope}/{step.get("name")}): continue-on-error 금지'

    # release.yml의 모든 checkout은 persist-credentials: false를 지정해야 한다.
    for job_id, step in _iter_steps(release):
        if str(step.get('uses', '')).startswith('actions/checkout@'):
            assert (step.get('with') or {}).get('persist-credentials') is False, (
                f'release.yml ({job_id}): actions/checkout에 persist-credentials: false 필수'
            )

    publish = release['jobs']['publish']
    # 태그가 달라도 최신 버전 조회부터 공개까지 한 번에 하나만 실행한다.
    assert publish.get('concurrency') == {'group': 'release-publish', 'cancel-in-progress': False}
    steps = publish['steps']

    def find_step_index(predicate, description):
        matches = [i for i, s in enumerate(steps) if predicate(s)]
        assert len(matches) == 1, f'{description}: expected 1 step, found {matches}'
        return matches[0]

    absent_idx = find_step_index(
        lambda s: 'check-release-absent' in _strip_pwsh_comments(s.get('run') or ''), 'check-release-absent'
    )
    download_idx = find_step_index(
        lambda s: str(s.get('uses', '')).startswith('actions/download-artifact@'), 'download-artifact'
    )
    signing_key_idx = find_step_index(
        lambda s: s.get('id') == 'signing_key' and 'prepare-key' in _strip_pwsh_comments(s.get('run') or ''),
        'signing_key',
    )
    sign_idx = find_step_index(
        lambda s: s.get('id') == 'sign' and "'sign'" in _strip_pwsh_comments(s.get('run') or ''), 'sign'
    )
    cleanup_idx = find_step_index(_has_active_key_cleanup, '서명 직후 활성 mvm-keys 삭제')
    create_idx = find_step_index(
        lambda s: 'gh release create' in _strip_pwsh_comments(s.get('run') or ''), 'gh release create'
    )
    publish_idx = find_step_index(
        lambda s: 'gh release edit' in _strip_pwsh_comments(s.get('run') or ''), 'gh release edit'
    )
    order = [absent_idx, download_idx, signing_key_idx, sign_idx, cleanup_idx, create_idx, publish_idx]
    assert order == sorted(order), f'publish 스텝 순서 위반: {order}'
    assert not any(step.get('if') for i, step in enumerate(steps) if i != cleanup_idx), 'publish 스텝은 앞 단계가 실패하면 멈춰야 함'

    # 검사한 산출물과 공개하는 산출물이 같은 실행의 같은 아티팩트여야 한다.
    build_steps = release['jobs']['build']['steps']
    uploads = [s['with']['name'] for s in build_steps if str(s.get('uses', '')).startswith('actions/upload-artifact@')]
    checked = release['jobs']['app-check']['with']['installer_artifact']
    assert uploads == [checked] == [steps[download_idx]['with']['name']]
    assert set(steps[download_idx]['with']) == {'name', 'path'}

    absent_active = _strip_pwsh_comments(steps[absent_idx].get('run') or '')
    assert re.search(r'check-release-absent\b.*--include-drafts\b', absent_active), (
        'check-release-absent 활성 명령에 --include-drafts 누락'
    )
    assert re.search(r'release_metadata\.py previous\b', absent_active) and '--allow-equal-version' not in absent_active, (
        '승인 뒤 최신 버전 재확인 누락'
    )
    assert release['jobs']['build']['outputs']['previous_tag'] == '${{ steps.previous.outputs.previous_tag }}'
    assert steps[absent_idx]['env']['PREVIOUS_TAG'] == '${{ needs.build.outputs.previous_tag }}'
    assert '--expected-tag=$env:PREVIOUS_TAG' in absent_active

    create_active = _strip_pwsh_comments(steps[create_idx].get('run') or '')
    create_flat = re.sub(r'`\s*\n\s*', ' ', create_active)
    assert re.search(r'(?:^|\s)--draft(?:\s|$)', create_flat), 'gh release create에 --draft 필수'
    assert not re.search(r'--draft\s*(?:=|\s)\s*false\b', create_flat, re.IGNORECASE), '--draft=false 금지'
    assert re.search(r'(?:^|\s)--verify-tag(?:\s|$)', create_flat), 'gh release create에 --verify-tag 필수'

    assert '--draft=false' in _strip_pwsh_comments(steps[publish_idx]['run'])

    setup_active = '\n'.join(_strip_pwsh_comments(s.get('run') or '') for s in setup_action['runs']['steps'])
    assert 'release_metadata.py check-python-version' in setup_active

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
    return {
        path.relative_to(ROOT / '.github').as_posix(): _load_yaml(path)
        for path in ALL_GHA_FILES
    }


def test_strip_pwsh_comments_preserves_block_comment_markers_inside_strings():
    script = """
    $msg = "keep <# literal #> and # hash"
    $single = 'also <# keep #> # here'
    <# real block comment #>
    Write-Host $msg # trailing comment
    """
    stripped = _strip_pwsh_comments(script)
    assert '"keep <# literal #> and # hash"' in stripped
    assert "'also <# keep #> # here'" in stripped
    assert 'real block comment' not in stripped
    assert 'trailing comment' not in stripped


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
    check_step = next(s for s in tampered['jobs']['preflight']['steps'] if s.get('id') == 'check')
    check_step['run'] += f'\necho {expr}\n'
    with pytest.raises(AssertionError, match='직접 보간 금지'):
        assert_no_run_interpolation(tampered, label='tampered')


def test_release_workflow_permissions_environment_secrets_and_gates():
    docs = _all_gha_docs()
    release = docs['workflows/release.yml']
    windows_tests = docs['workflows/windows-tests.yml']
    setup_action = docs['actions/setup-windows-build/action.yml']
    build_action = docs['actions/run-release-build/action.yml']

    release_on = release.get('on') or release.get(True)
    assert release_on['push']['tags'] == ['v*.*.*']
    dispatch_inputs = release_on['workflow_dispatch']['inputs']
    assert dispatch_inputs['dry_run']['default'] is True
    assert dispatch_inputs['skip_tests']['default'] is False

    tests_on = windows_tests.get('on') or windows_tests.get(True)
    assert 'workflow_call' in tests_on

    assert release['permissions'] == {'contents': 'read'}
    jobs = release['jobs']
    assert jobs['preflight']['permissions'] == {'contents': 'read', 'actions': 'read'}
    assert jobs['test']['uses'] == './.github/workflows/windows-tests.yml'
    assert jobs['build']['permissions'] == {'contents': 'read'}
    assert jobs['publish']['permissions'] == {'contents': 'write'}
    assert [name for name, job in jobs.items() if 'environment' in job] == ['publish']
    assert jobs['publish']['environment'] == 'release'

    assert_all_workflows_secret_boundaries(docs)
    assert_build_job_if_gates(release)
    assert_release_operational_guards(release, windows_tests, setup_action, build_action)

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


GATE_MUTATIONS = {
    'build_allow_cancelled': ('build', '!cancelled() &&', 'always() &&'),
    'build_skip_with_tests': ('build', '!cancelled() &&', ''),
    'build_allow_preflight_failure': ('build', "needs.preflight.result == 'success' &&", ''),
    'build_allow_test_failure': ('build', "needs.test.result == 'success'", 'always()'),
    'build_allow_unexplained_skip': ('build', "&& needs.preflight.outputs.run_tests != 'true'", ''),
    'publish_allow_cancelled': ('publish', '!cancelled() &&', 'always() &&'),
    'publish_skip_with_tests': ('publish', '!cancelled() &&', ''),
    'publish_allow_build_failure': ('publish', "needs.build.result == 'success' &&", ''),
    'publish_allow_app_check_failure': ('publish', "needs.app-check.result == 'success' &&", ''),
    'publish_allow_dry_run': ('publish', "&& needs.preflight.outputs.mode == 'release'", ''),
}


@pytest.mark.parametrize('mutation', [
    'workflow_env_secret',
    'job_env_secret',
    'job_env_gh_token',
    'secrets_case_insensitive',
    'secrets_bracket_syntax',
    'github_token_leak',
    'tojson_secrets',
    'step_with_secret',
    'secrets_inherit',
    'signing_secret_in_windows_tests',
    'dry_run_secret',
    *GATE_MUTATIONS,
    'tamper_test_if',
    'drop_test_from_needs',
    'publish_before_cleanup',
    'publish_other_artifact',
    'comment_out_remove_item',
    'write_host_fake_remove_item',
    'wrong_cleanup_dir',
    'comment_out_include_drafts',
    'publish_older_version',
    'publish_parallel_tags',
    'publish_changed_base',
    'draft_false_flag',
    'comment_out_junit_no_skips',
    'step_continue_on_error_true',
    'windows_tests_step_continue_on_error_true',
    'job_continue_on_error_true',
    'missing_persist_credentials',
])
def test_workflow_security_and_gate_validators_catch_regressions(mutation):
    docs = copy.deepcopy(_all_gha_docs())
    release = docs['workflows/release.yml']
    windows_tests = docs['workflows/windows-tests.yml']
    setup_action = docs['actions/setup-windows-build/action.yml']
    build_action = docs['actions/run-release-build/action.yml']
    rel_steps = release['jobs']['publish']['steps']

    if mutation == 'workflow_env_secret':
        release['env'] = {'MVM_UPDATE_SIGNING_PASSWORD': '${{ secrets.UPDATE_SIGNING_PASSWORD }}'}
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'job_env_secret':
        release['jobs']['publish']['env']['MVM_UPDATE_SIGNING_KEY_PEM'] = '${{ secrets.UPDATE_SIGNING_KEY_PEM }}'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'job_env_gh_token':
        release['jobs']['publish']['env']['GH_TOKEN'] = '${{ secrets.GITHUB_TOKEN }}'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'secrets_case_insensitive':
        release['jobs']['build']['env']['LEAK'] = '${{ Secrets.UPDATE_SIGNING_PASSWORD }}'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'secrets_bracket_syntax':
        release['jobs']['build']['env']['LEAK'] = "${{ secrets['UPDATE_SIGNING_KEY_PEM'] }}"
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'github_token_leak':
        release['jobs']['publish']['env']['GH_TOKEN'] = '${{ github.token }}'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'tojson_secrets':
        release['jobs']['preflight']['env'] = {'DUMP': '${{ toJSON(secrets) }}'}
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'step_with_secret':
        build_step = next(s for s in release['jobs']['build']['steps'] if s.get('id') == 'build')
        build_step['with']['token'] = '${{ secrets.UPDATE_SIGNING_PASSWORD }}'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'secrets_inherit':
        release['jobs']['test']['secrets'] = 'inherit'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'signing_secret_in_windows_tests':
        windows_tests['jobs']['pytest']['env']['LEAK'] = '${{ secrets.UPDATE_SIGNING_KEY_PEM }}'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation == 'dry_run_secret':
        release['jobs']['build']['env']['MVM_UPDATE_SIGNING_PASSWORD'] = '${{ secrets.UPDATE_SIGNING_PASSWORD }}'
        with pytest.raises(AssertionError):
            assert_all_workflows_secret_boundaries(docs)
    elif mutation in GATE_MUTATIONS:
        job_id, old, new = GATE_MUTATIONS[mutation]
        expr = release['jobs'][job_id]['if']
        assert old in expr
        release['jobs'][job_id]['if'] = expr.replace(old, new)
        with pytest.raises(AssertionError):
            assert_build_job_if_gates(release)
    elif mutation == 'tamper_test_if':
        release['jobs']['test']['if'] = 'false'
        with pytest.raises(AssertionError):
            assert_build_job_if_gates(release)
    elif mutation == 'drop_test_from_needs':
        release['jobs']['build']['needs'] = ['preflight']
        with pytest.raises(AssertionError):
            assert_build_job_if_gates(release)
    elif mutation == 'publish_before_cleanup':
        rel_steps.insert(0, rel_steps.pop())
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'publish_other_artifact':
        step = next(s for s in rel_steps if str(s.get('uses', '')).startswith('actions/download-artifact@'))
        step['with']['run-id'] = '1'
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'comment_out_remove_item':
        step = next(s for s in rel_steps if s.get('name') == '임시 서명 키 디렉터리 강제 삭제')
        step['run'] = step['run'].replace('Remove-Item', '# Remove-Item')
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'write_host_fake_remove_item':
        step = next(s for s in rel_steps if s.get('name') == '임시 서명 키 디렉터리 강제 삭제')
        step['run'] = step['run'].replace(
            'Remove-Item -LiteralPath $KeyDir -Recurse -Force',
            'Write-Host "Remove-Item -LiteralPath $KeyDir -Recurse -Force"',
        )
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'wrong_cleanup_dir':
        step = next(s for s in rel_steps if s.get('name') == '임시 서명 키 디렉터리 강제 삭제')
        step['run'] = step['run'].replace("'mvm-keys'", "'other-dir'")
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'comment_out_include_drafts':
        step = next(s for s in rel_steps if 'check-release-absent' in (s.get('run') or ''))
        step['run'] = step['run'].replace(' --include-drafts', ' # --include-drafts')
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'publish_older_version':
        step = next(s for s in rel_steps if 'check-release-absent' in (s.get('run') or ''))
        step['run'] = step['run'].replace('release_metadata.py previous', 'release_metadata.py check-release-absent')
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'publish_parallel_tags':
        release['jobs']['publish']['concurrency']['group'] = 'release-${{ github.ref }}'
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'publish_changed_base':
        step = next(s for s in rel_steps if 'check-release-absent' in (s.get('run') or ''))
        step['run'] = step['run'].replace('--expected-tag=$env:PREVIOUS_TAG', '')
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'draft_false_flag':
        step = next(s for s in rel_steps if 'gh release create' in (s.get('run') or ''))
        step['run'] = step['run'].replace('--draft', '--draft=false')
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'comment_out_junit_no_skips':
        step = next(s for s in build_action['runs']['steps'] if 'check-junit-no-skips' in (s.get('run') or ''))
        step['run'] = step['run'].replace(
            '.venv/Scripts/python.exe -X utf8 scripts/release_metadata.py check-junit-no-skips',
            '# .venv/Scripts/python.exe -X utf8 scripts/release_metadata.py check-junit-no-skips',
        )
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'step_continue_on_error_true':
        step = next(s for s in rel_steps if s.get('id') == 'sign')
        step['continue-on-error'] = True
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'windows_tests_step_continue_on_error_true':
        step = next(s for s in windows_tests['jobs']['pytest']['steps'] if s.get('name') == 'pytest')
        step['continue-on-error'] = True
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'job_continue_on_error_true':
        windows_tests['jobs']['pytest']['continue-on-error'] = True
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)
    elif mutation == 'missing_persist_credentials':
        checkout = next(s for s in rel_steps if str(s.get('uses', '')).startswith('actions/checkout@'))
        checkout['with'].pop('persist-credentials', None)
        with pytest.raises(AssertionError):
            assert_release_operational_guards(release, windows_tests, setup_action, build_action)


def test_release_start_can_see_tags_and_dispatch_from_main():
    start = _load_yaml(ROOT / '.github/workflows/release-start.yml')
    assert (start.get('on') or start.get(True)) == {'push': {'branches': ['main'], 'paths': ['pyproject.toml', 'docs/releases/**']}}
    job, = start['jobs'].values()
    assert job['permissions'] == {'contents': 'write', 'actions': 'write'}
    checkout = next(s for s in job['steps'] if str(s.get('uses', '')).startswith('actions/checkout@'))
    # 태그를 받지 않으면 버전이 그대로인 변경도 새 버전으로 본다.
    assert checkout['with'] == {'fetch-depth': 0, 'persist-credentials': False}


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


def test_every_setup_uv_step_pins_the_same_exact_uv_version():
    pinned = [(f'{name} ({scope})', (step.get('with') or {}).get('version'))
              for name, doc in _all_gha_docs().items() for scope, step in _iter_steps(doc)
              if str(step.get('uses', '')).startswith('astral-sh/setup-uv@')]
    assert pinned, 'astral-sh/setup-uv 스텝을 찾지 못함'
    for where, version in pinned:
        assert isinstance(version, str) and re.fullmatch(r'\d+\.\d+\.\d+', version), (
            f'{where}: setup-uv에 정확한 X.Y.Z version 필수 (현재 {version!r})'
        )
    assert len({version for _, version in pinned}) == 1, f'setup-uv 버전 불일치: {pinned}'


def test_main_tests_and_release_reuse_only_what_windows_tests_record():
    windows_tests, main_tests, release = (_load_yaml(ROOT / f'.github/workflows/{name}.yml')
                                          for name in ('windows-tests', 'main-tests', 'release'))
    steps = [step for scope, step in _iter_steps(windows_tests) if scope == 'pytest']
    # read_text가 Windows checkout의 CRLF를 LF로 맞춘다.
    tools = ''.join((ROOT / name).read_text(encoding='utf-8')
                    for name in ('.python-version', 'scripts/install_libmpv.py', 'scripts/bundle_ffmpeg.py'))
    expected_key = f'windows-test-tools-{hashlib.sha256(tools.encode()).hexdigest()[:12]}'
    cache_keys = [step['with']['key'] for step in steps if str(step.get('uses', '')).startswith('actions/cache@')]
    finder_keys = [step['env']['CACHE_KEY'] for doc in (main_tests, release) for _, step in _iter_steps(doc)
                   if 'find_tested_run.py' in step.get('run', '')]
    assert [*cache_keys, *finder_keys] == [expected_key] * 3, '세 워크플로의 캐시 key를 이 값으로 바꾼다'

    job = windows_tests['jobs']['pytest']
    shards = job['strategy']['matrix']['shard']
    assert shards == list(range(1, len(shards) + 1))
    assert job['env']['MVM_TEST_SHARD'] == '${{ matrix.shard }}/' + str(len(shards))
    uploads = [step['with']['name'] for step in steps if str(step.get('uses', '')).startswith('actions/upload-artifact@')]
    assert uploads == ['pytest-results-${{ env.tree }}-${{ matrix.shard }}']
    # 조각에서 빠지는 frontend_tools 테스트는 이 작업이 돌린다.
    assert any('-m frontend_tools' in step.get('run', '') for scope, step in _iter_steps(windows_tests) if scope == 'web')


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
    assert '1.23.0' in packages['onnxruntime-directml']


def test_windows_locks_only_the_directml_build_of_onnxruntime():
    # 두 배포판은 같은 onnxruntime 폴더를 쓴다. 함께 설치되면 나중 것이 앞의 DLL을 덮어쓴다(ADR-0011).
    lock = tomllib.loads((ROOT / 'uv.lock').read_text(encoding='utf-8'))
    windows = {'onnxruntime-directml': "sys_platform == 'win32'", 'onnxruntime': "sys_platform != 'win32'"}
    dependencies = [dependency for entry in lock['package'] for dependency in entry.get('dependencies', ())
                    if dependency['name'] in windows]
    assert {dependency['name'] for dependency in dependencies} == set(windows)
    for dependency in dependencies:
        assert windows[dependency['name']] in dependency.get('marker', ''), dependency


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
    # Valid EncryptedPrivateKeyInfo outer ASN.1 SEQUENCE with empty OCTET STRING (04 00) ciphertext.
    empty_ct_der = bytes.fromhex('3011300d06092a864886f70d01050d05000400')
    empty_ct_pem = (
        '-----BEGIN ENCRYPTED PRIVATE KEY-----\n'
        + base64.b64encode(empty_ct_der).decode('ascii') + '\n'
        + '-----END ENCRYPTED PRIVATE KEY-----\n'
    )
    encrypted_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(password.encode('utf-8')),
    ).decode('ascii')
    encoded_secret = base64.b64encode(encrypted_pem.encode('ascii')).decode('ascii')

    with tempfile.TemporaryDirectory(prefix='mvm-key-test-') as temp_dir:
        for label, bad_pem in (
            ('plain', plain_pem),
            ('fake-header', fake_encrypted_header_plain_body),
            ('garbage-der', fake_encrypted_garbage),
            ('empty-ciphertext', empty_ct_pem),
        ):
            target = Path(temp_dir) / f'bad-{label}' / 'update-ed25519.pem'
            with pytest.raises(ValueError):
                keytool.materialize_signing_key(target, bad_pem)
            assert not target.exists()
            assert not target.parent.exists()

        cli_plain_target = Path(temp_dir) / 'cli-plain' / 'update-ed25519.pem'
        monkeypatch.setenv(keytool.KEY_PEM_ENV, plain_pem)
        with pytest.raises(SystemExit) as exc_info:
            meta.main(['prepare-key', '--private-key', str(cli_plain_target)])
        assert exc_info.value.code != 0
        assert not cli_plain_target.exists()

        key_path = Path(temp_dir) / 'mvm-keys' / 'update-ed25519.pem'
        info = keytool.materialize_signing_key(key_path, encoded_secret)
        assert info['encrypted'] is True
        assert info['acl'] == 'verified'
        assert key_path.is_file()

        monkeypatch.setenv(keytool.PASSWORD_ENV, password)
        monkeypatch.setattr(update_manifest, 'UPDATE_PUBLIC_KEY', key.public_key().public_bytes_raw())
        loaded = meta.checked_signing_key(key_path)
        assert loaded.public_key().public_bytes_raw() == key.public_key().public_bytes_raw()

        with pytest.raises(FileExistsError):
            keytool.materialize_signing_key(key_path, encoded_secret)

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

        bad_key_path = Path(temp_dir) / 'mvm-keys-bad' / 'update-ed25519.pem'
        with pytest.raises(ValueError, match='simulated acl failure'):
            keytool.materialize_signing_key(
                bad_key_path, encoded_secret,
                check_file=lambda p: (_ for _ in ()).throw(ValueError('simulated acl failure')),
            )
        assert not bad_key_path.exists()

    with pytest.raises(ValueError, match='outside repositories'):
        keytool.materialize_signing_key(ROOT / 'dist/forbidden.pem', encoded_secret)


def test_notes_skips_current_tag_on_tag_push(release_tools, tmp_path):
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
    assert meta.FULL_INSTALL_NOTE in full_only['notes']
    assert full_only['notes'].endswith('- VideoCabinet 릴리스 워크플로우 추가')

    with_patch = meta.format_release_notes(collected['subjects'], patch_available=True)
    assert meta.FULL_INSTALL_NOTE not in with_patch['notes']

    # v0.10.0은 태그만 있고 공개되지 않았다. 다음 버전의 노트에 그 변경도 들어가야 한다.
    git('commit', '--allow-empty', '-m', '빌드 실패 수정')
    after_unpublished = meta.collect_release_subjects('0.10.1', repo=repo, previous_tag='v0.9.0')
    assert after_unpublished['subjects'] == ['VideoCabinet 릴리스 워크플로우 추가', '빌드 실패 수정']


def test_write_sha256_checksum_format(release_tools, tmp_path):
    meta, _, _ = release_tools
    target = tmp_path / 'VideoCabinet-Setup-0.10.0.exe'
    payload = b'synthetic installer payload'
    target.write_bytes(payload)
    result = meta.write_sha256_checksum(target)
    expected_digest = hashlib.sha256(payload).hexdigest()
    assert result['sha256'] == expected_digest
    checksum_path = tmp_path / 'VideoCabinet-Setup-0.10.0.exe.sha256'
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

    # 빈 응답, 비정상 최상위/혼합/누락 tag_name JSON 응답은 모두 명시 오류로 차단한다.
    for malformed in (b'', b'   ', b'{}', b'"not-a-list"', b'[123]', b'[[123]]', b'[{}]', b'[{}, []]'):
        def bad_api(endpoint, *, optional=False, binary=False, paginate=False, payload=malformed):
            if endpoint.endswith('/releases/tags/v0.10.0'):
                return None
            if '/releases?' in endpoint:
                return payload
            return b'{}'
        with pytest.raises(ValueError, match='Invalid GitHub releases'):
            meta.check_release_absent(RELEASE_REPOSITORY, 'v0.10.0', api=bad_api, include_drafts=True)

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

    with pytest.raises(ValueError, match='tags/v3.10.11:7d4cc5a'):
        meta.check_python_version(py_file, actual='3.10.11', sys_version=uv_managed_sig)

    # 빈 sys_version도 IndexError 없이 명확한 ValueError를 발생시킨다.
    with pytest.raises(ValueError, match='<empty>'):
        meta.check_python_version(py_file, actual='3.10.11', sys_version='')

    override = meta.check_python_version(
        py_file, actual='3.10.11', sys_version=uv_managed_sig, allow_non_ci_build=True,
    )
    assert override['matched'] is True and override['ci_build_matched'] is False

    # EXPECTED_PYTHON_BUILD_SIGNATURES에 등록되지 않은 버전은 fail-closed로 차단한다.
    unknown_py_file = tmp_path / '.python-version-unknown'
    unknown_py_file.write_text('3.10.99\n', encoding='utf-8')
    with pytest.raises(ValueError, match='시그니처가 없습니다'):
        meta.check_python_version(unknown_py_file, actual='3.10.99', sys_version='3.10.99')
    unknown_override = meta.check_python_version(
        unknown_py_file, actual='3.10.99', sys_version='3.10.99', allow_non_ci_build=True,
    )
    assert unknown_override['ci_build_matched'] is False

    with pytest.raises(ValueError, match='3.10.11'):
        meta.check_python_version(py_file, actual='3.10.6', sys_version='3.10.6', allow_non_ci_build=True)


@pytest.mark.parametrize('expected, current', [('v1.3.0', 'v1.4.0'), ('v1.3.0', None), ('', 'v1.3.0')])
def test_publish_requires_the_release_used_for_the_build(release_tools, monkeypatch, capsys, expected, current):
    meta, _, _ = release_tools
    monkeypatch.setattr(meta, 'previous_release', lambda *args: {'tag': current})
    command = ['previous', '--repository', RELEASE_REPOSITORY, '--version', '1.5.0']
    assert meta.main([*command, f'--expected-tag={current or ""}']) == 0
    with pytest.raises(SystemExit) as error:
        meta.main([*command, f'--expected-tag={expected}'])
    assert error.value.code == 1 and '빌드' in capsys.readouterr().err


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


@pytest.mark.parametrize('mode', ['utf8-env', 'default-env', 'cp1252-strict', 'cp1252-default'])
def test_cache_lock_notice_writes_to_stderr_not_stdout(tmp_path, mode):
    """CI(UTF-8)·기본 Windows(cp949/cp1252)·엄격 cp1252 모두 stdout을 오염시키지 않고 stderr로 대기 안내를 출력한다."""
    script = ROOT / 'scripts/install_libmpv.py'
    cache = tmp_path / 'cache'
    cache.mkdir()
    meta_file = tmp_path / 'stderr-meta.json'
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
import json, runpy, sys
from pathlib import Path
if sys.argv[4] == 'strict':
    sys.stderr.reconfigure(encoding='cp1252', errors='strict')
Path(sys.argv[3]).write_text(json.dumps({
    'encoding': sys.stderr.encoding,
    'errors': sys.stderr.errors,
}), encoding='utf-8')
m = runpy.run_path(sys.argv[1])
try:
    with m['cache_lock'](Path(sys.argv[2]), timeout=0.15, name='test.exe'):
        pass
except TimeoutError:
    pass
'''
    clean_env = {k: v for k, v in os.environ.items() if k.upper() not in ('PYTHONUTF8', 'PYTHONIOENCODING')}
    if mode == 'utf8-env':
        clean_env['PYTHONUTF8'] = '1'
        clean_env['PYTHONIOENCODING'] = 'utf-8'
    elif mode == 'cp1252-default':
        clean_env['PYTHONIOENCODING'] = 'cp1252'

    cmd = [sys.executable, '-c', waiter_code, str(script), str(cache), str(meta_file),
           'strict' if mode == 'cp1252-strict' else 'normal']
    owner = subprocess.Popen([sys.executable, '-c', owner_code, str(script), str(cache)], env=clean_env)
    try:
        deadline = time.monotonic() + 15
        while not (cache / 'ready').exists() and owner.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (cache / 'ready').exists()
        waiter = subprocess.run(cmd, env=clean_env, capture_output=True, timeout=15)
        assert waiter.returncode == 0, waiter.stderr
        assert waiter.stdout == b''

        expected = '다른 프로세스가 test.exe 캐시를 준비 중입니다. 잠금 해제를 기다립니다.'
        if mode in ('utf8-env', 'cp1252-strict'):
            assert expected in waiter.stderr.decode('utf-8')
        else:
            info = json.loads(meta_file.read_text(encoding='utf-8'))
            child_enc = info['encoding'] or 'utf-8'
            child_err = info['errors'] or 'backslashreplace'
            expected_bytes = expected.encode(child_enc, errors=child_err)
            assert expected_bytes in waiter.stderr
    finally:
        (cache / 'release').touch()
        owner.wait(timeout=15)


def test_cache_lock_handles_none_and_bufferless_stderr_safely(tmp_path, monkeypatch):
    """sys.stderr가 None이거나 .buffer 없는 스트림에서 UnicodeEncodeError가 나도 stdout 오염·예외 없이 처리한다."""
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    installer = importlib.import_module('install_libmpv')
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
    owner = subprocess.Popen([sys.executable, '-c', owner_code, str(ROOT / 'scripts/install_libmpv.py'), str(cache)])
    try:
        deadline = time.monotonic() + 15
        while not (cache / 'ready').exists() and owner.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert (cache / 'ready').exists()

        stdout_buf = io.StringIO()
        monkeypatch.setattr(sys, 'stdout', stdout_buf)
        monkeypatch.setattr(sys, 'stderr', None)
        with pytest.raises(TimeoutError):
            with installer.cache_lock(cache, timeout=0.15, name='test.exe'):
                pass
        assert stdout_buf.getvalue() == ''

        class StrictAsciiBufferlessStream:
            encoding = 'ascii'

            def __init__(self):
                self.chunks = []

            def write(self, text):
                text.encode('ascii')
                self.chunks.append(text)
                return len(text)

            def flush(self):
                pass

        stream = StrictAsciiBufferlessStream()
        monkeypatch.setattr(sys, 'stderr', stream)
        with pytest.raises(TimeoutError):
            with installer.cache_lock(cache, timeout=0.15, name='test.exe'):
                pass
        assert stdout_buf.getvalue() == ''
        assert 'test.exe' in ''.join(stream.chunks)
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
