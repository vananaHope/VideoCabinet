from __future__ import annotations

import copy
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / 'scripts' / 'ci_changes.py'
WINDOWS_TESTS_YML = ROOT / '.github' / 'workflows' / 'windows-tests.yml'
FRONTEND_YML = ROOT / '.github' / 'workflows' / 'frontend.yml'


def _load_ci_changes():
    assert SCRIPT_PATH.exists(), f'scripts/ci_changes.py 파일이 없습니다: {SCRIPT_PATH}'
    spec = importlib.util.spec_from_file_location('ci_changes', SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def ci_changes():
    return _load_ci_changes()


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding='utf-8'))


def _iter_steps(doc: dict):
    for job_id, job in (doc.get('jobs') or {}).items():
        if isinstance(job, dict):
            for step in job.get('steps', ()):
                for inner in step.get('parallel', (step,)):
                    yield (job_id, inner)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ['git', *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding='utf-8',
    )
    return result.stdout.strip()


def _init_repo(repo: Path) -> str:
    _git(repo, 'init', '-b', 'main')
    _git(repo, 'config', 'user.email', 'ci-test@example.invalid')
    _git(repo, 'config', 'user.name', 'CI Test')
    (repo / 'src').mkdir(parents=True, exist_ok=True)
    (repo / 'docs').mkdir(parents=True, exist_ok=True)
    (repo / 'frontend').mkdir(parents=True, exist_ok=True)
    (repo / 'src' / 'app.py').write_text('x = 1\n', encoding='utf-8')
    (repo / 'docs' / 'guide.md').write_text('# Guide\n', encoding='utf-8')
    (repo / 'frontend' / 'index.ts').write_text('export const a = 1;\n', encoding='utf-8')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-m', '초기 커밋')
    return _git(repo, 'rev-parse', 'HEAD')


def _make_pr_merge_commit(repo: Path, mutate_fn) -> tuple[str, str]:
    base_sha = _git(repo, 'rev-parse', 'HEAD')
    _git(repo, 'checkout', '-b', 'feature')
    mutate_fn(repo)
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-m', 'PR 변경')
    head_sha = _git(repo, 'rev-parse', 'HEAD')
    _git(repo, 'checkout', 'main')
    _git(repo, 'merge', '--no-ff', 'feature', '-m', 'Merge PR')
    return base_sha, head_sha


@pytest.mark.parametrize(
    ('paths', 'expected_tests', 'expected_frontend'),
    [
        ([], False, False),
        (['docs/development.md'], False, False),
        (['docs/assets/readme/library.png', 'docs/adr/0001-stack.md'], False, False),
        (['README.md', 'GLOSSARY.md', 'src/notes/readme.md'], False, False),
        (['LICENSE', 'LICENSE.md', 'LICENSE.txt'], False, False),
        (['.github/ISSUE_TEMPLATE/bug.yml', '.github/ISSUE_TEMPLATE/config.yml'], False, False),
        ([r'.\docs\development.md', './.github/ISSUE_TEMPLATE/bug.yml'], False, False),
        (['src/LICENSE_helper.py'], True, False),
        (['src/my_video_manager/core.py'], True, False),
        (['pyproject.toml'], True, False),
        (['tests/test_core.py'], True, False),
        (['docs/development.md', 'src/my_video_manager/core.py'], True, False),
        (['frontend/src/App.tsx'], True, True),
        ([r'.\frontend\src\App.tsx'], True, True),
        (['frontend/README.md'], False, True),
        (['.github/workflows/frontend.yml'], True, True),
        (['./.github/workflows/frontend.yml'], True, True),
        (['.github/workflows/windows-tests.yml'], True, True),
        (['scripts/ci_changes.py'], True, True),
        (['docs/development.md', 'frontend/src/App.tsx'], True, True),
    ],
)
def test_classify_paths(ci_changes, paths, expected_tests, expected_frontend):
    flags = ci_changes.classify_paths(paths)
    assert flags == ci_changes.ChangeFlags(tests=expected_tests, frontend=expected_frontend)


def test_detect_changes_non_pr_events(ci_changes, capsys):
    assert ci_changes.detect_changes('workflow_call') == ci_changes.ChangeFlags(tests=True, frontend=False)
    assert ci_changes.detect_changes('workflow_dispatch') == ci_changes.ChangeFlags(tests=True, frontend=True)

    # reusable workflow(workflow_call) 내부에서는 github.event_name이 호출자 이벤트로 들어온다.
    assert ci_changes.detect_changes(
        'push',
        workflow_ref='vananaHope/VideoCabinet/.github/workflows/main-tests.yml@refs/heads/main',
    ) == ci_changes.ChangeFlags(tests=True, frontend=False)
    assert ci_changes.detect_changes(
        'push',
        workflow_ref='vananaHope/VideoCabinet/.github/workflows/release.yml@refs/tags/v1.2.3',
    ) == ci_changes.ChangeFlags(tests=True, frontend=False)
    assert ci_changes.detect_changes(
        'workflow_dispatch',
        workflow_ref='vananaHope/VideoCabinet/.github/workflows/release.yml@refs/heads/main',
    ) == ci_changes.ChangeFlags(tests=True, frontend=False)

    assert ci_changes.detect_changes(
        'workflow_dispatch',
        workflow_ref='vananaHope/VideoCabinet/.github/workflows/windows-tests.yml@refs/heads/main',
    ) == ci_changes.ChangeFlags(tests=True, frontend=True)

    for bad_ref in (
        '',
        'garbage',
        'vananaHope/VideoCabinet/.github/workflows/main-tests.yml',
        'vananaHope/VideoCabinet/.github/workflows/@refs/heads/main',
        'vananaHope/VideoCabinet/.github/workflows/main-tests.yml@',
    ):
        assert ci_changes.detect_changes('push', workflow_ref=bad_ref) == ci_changes.ChangeFlags(
            tests=True, frontend=True
        )
        assert capsys.readouterr().err

    unknown = ci_changes.detect_changes('schedule')
    assert unknown == ci_changes.ChangeFlags(tests=True, frontend=True)
    assert capsys.readouterr().err


def test_detect_changes_merge_commit_docs_only(ci_changes, tmp_path, monkeypatch):
    _init_repo(tmp_path)

    def mutate(repo: Path):
        (repo / 'docs' / 'guide.md').write_text('# Updated\n', encoding='utf-8')
        (repo / 'README.md').write_text('# Root\n', encoding='utf-8')

    base_sha, head_sha = _make_pr_merge_commit(tmp_path, mutate)
    monkeypatch.chdir(tmp_path)

    flags = ci_changes.detect_changes(
        'pull_request',
        base_sha=base_sha,
        head_sha=head_sha,
        workflow_ref='vananaHope/VideoCabinet/.github/workflows/windows-tests.yml@refs/pull/42/merge',
    )
    assert flags == ci_changes.ChangeFlags(tests=False, frontend=False)


def test_detect_changes_merge_commit_src_change(ci_changes, tmp_path, monkeypatch):
    _init_repo(tmp_path)

    def mutate(repo: Path):
        (repo / 'src' / 'app.py').write_text('x = 2\n', encoding='utf-8')

    base_sha, head_sha = _make_pr_merge_commit(tmp_path, mutate)
    monkeypatch.chdir(tmp_path)

    flags = ci_changes.detect_changes('pull_request', base_sha=base_sha, head_sha=head_sha)
    assert flags == ci_changes.ChangeFlags(tests=True, frontend=False)


def test_detect_changes_merge_commit_frontend_delete(ci_changes, tmp_path, monkeypatch):
    _init_repo(tmp_path)

    def mutate(repo: Path):
        (repo / 'frontend' / 'index.ts').unlink()

    base_sha, head_sha = _make_pr_merge_commit(tmp_path, mutate)
    monkeypatch.chdir(tmp_path)

    flags = ci_changes.detect_changes('pull_request', base_sha=base_sha, head_sha=head_sha)
    assert flags == ci_changes.ChangeFlags(tests=True, frontend=True)


def test_detect_changes_merge_commit_rename_from_src_to_docs_runs_tests(ci_changes, tmp_path, monkeypatch):
    _init_repo(tmp_path)

    def mutate(repo: Path):
        _git(repo, 'mv', 'src/app.py', 'docs/app.md')

    base_sha, head_sha = _make_pr_merge_commit(tmp_path, mutate)
    monkeypatch.chdir(tmp_path)

    flags = ci_changes.detect_changes('pull_request', base_sha=base_sha, head_sha=head_sha)
    assert flags == ci_changes.ChangeFlags(tests=True, frontend=False)


def test_detect_changes_non_merge_fallback_base_head(ci_changes, tmp_path, monkeypatch):
    base_sha = _init_repo(tmp_path)
    _git(tmp_path, 'checkout', '-b', 'feature')
    (tmp_path / 'docs' / 'guide.md').write_text('# Only docs\n', encoding='utf-8')
    _git(tmp_path, 'add', '-A')
    _git(tmp_path, 'commit', '-m', '문서 수정')
    head_sha = _git(tmp_path, 'rev-parse', 'HEAD')
    monkeypatch.chdir(tmp_path)

    flags = ci_changes.detect_changes('pull_request', base_sha=base_sha, head_sha=head_sha)
    assert flags == ci_changes.ChangeFlags(tests=False, frontend=False)

    (tmp_path / 'frontend' / 'index.ts').write_text('export const a = 2;\n', encoding='utf-8')
    _git(tmp_path, 'add', '-A')
    _git(tmp_path, 'commit', '-m', '프런트 수정')
    head_sha2 = _git(tmp_path, 'rev-parse', 'HEAD')

    flags2 = ci_changes.detect_changes('pull_request', base_sha=base_sha, head_sha=head_sha2)
    assert flags2 == ci_changes.ChangeFlags(tests=True, frontend=True)


def test_detect_changes_fail_closed_on_missing_refs_or_git_error(ci_changes, tmp_path, monkeypatch, capsys):
    _init_repo(tmp_path)
    monkeypatch.chdir(tmp_path)

    flags = ci_changes.detect_changes('pull_request')
    assert flags == ci_changes.ChangeFlags(tests=True, frontend=True)
    assert capsys.readouterr().err

    flags_bad = ci_changes.detect_changes('pull_request', base_sha='0' * 40, head_sha='1' * 40)
    assert flags_bad == ci_changes.ChangeFlags(tests=True, frontend=True)
    assert capsys.readouterr().err

    def broken_runner(_args):
        raise OSError('git not found')

    flags_err = ci_changes.detect_changes('pull_request', git_runner=broken_runner)
    assert flags_err == ci_changes.ChangeFlags(tests=True, frontend=True)
    assert capsys.readouterr().err


@pytest.mark.parametrize(
    ('kwargs', 'expected_ok'),
    [
        (dict(changes_result='success', tests_required=False, frontend_required=False,
              web_result='skipped', pytest_result='skipped', frontend_result='skipped'), True),
        (dict(changes_result='success', tests_required=True, frontend_required=False,
              web_result='success', pytest_result='success', frontend_result='skipped'), True),
        (dict(changes_result='success', tests_required=True, frontend_required=True,
              web_result='success', pytest_result='success', frontend_result='success'), True),
        (dict(changes_result='success', tests_required=False, frontend_required=True,
              web_result='skipped', pytest_result='skipped', frontend_result='success'), True),
        (dict(changes_result='success', tests_required=False, frontend_required=False,
              web_result='success', pytest_result='success', frontend_result='success'), True),
        (dict(changes_result='failure', tests_required=False, frontend_required=False,
              web_result='skipped', pytest_result='skipped', frontend_result='skipped'), False),
        (dict(changes_result='cancelled', tests_required=False, frontend_required=False,
              web_result='skipped', pytest_result='skipped', frontend_result='skipped'), False),
        (dict(changes_result='skipped', tests_required=False, frontend_required=False,
              web_result='skipped', pytest_result='skipped', frontend_result='skipped'), False),
        (dict(changes_result='', tests_required=False, frontend_required=False,
              web_result='skipped', pytest_result='skipped', frontend_result='skipped'), False),
        (dict(changes_result='success', tests_required=True, frontend_required=False,
              web_result='skipped', pytest_result='success', frontend_result='skipped'), False),
        (dict(changes_result='success', tests_required=True, frontend_required=False,
              web_result='success', pytest_result='skipped', frontend_result='skipped'), False),
        (dict(changes_result='success', tests_required=True, frontend_required=True,
              web_result='success', pytest_result='success', frontend_result='skipped'), False),
        (dict(changes_result='success', tests_required=True, frontend_required=True,
              web_result='failure', pytest_result='success', frontend_result='success'), False),
        (dict(changes_result='success', tests_required=True, frontend_required=True,
              web_result='success', pytest_result='failure', frontend_result='success'), False),
        (dict(changes_result='success', tests_required=True, frontend_required=True,
              web_result='success', pytest_result='success', frontend_result='failure'), False),
        (dict(changes_result='success', tests_required=True, frontend_required=True,
              web_result='cancelled', pytest_result='success', frontend_result='success'), False),
        (dict(changes_result='success', tests_required=False, frontend_required=False,
              web_result='failure', pytest_result='skipped', frontend_result='skipped'), False),
        (dict(changes_result='success', tests_required=False, frontend_required=False,
              web_result='skipped', pytest_result='skipped', frontend_result='cancelled'), False),
        (dict(changes_result='success', tests_required=True, frontend_required=False,
              web_result='', pytest_result='success', frontend_result='skipped'), False),
        (dict(changes_result='success', tests_required=False, frontend_required=False,
              web_result='skipped', pytest_result='unknown', frontend_result='skipped'), False),
    ],
)
def test_evaluate_gate(ci_changes, kwargs, expected_ok):
    verdict = ci_changes.evaluate_gate(**kwargs)
    assert isinstance(verdict, ci_changes.GateVerdict)
    assert verdict.ok is expected_ok
    if expected_ok:
        assert verdict.reasons == ()
    else:
        assert len(verdict.reasons) >= 1


def _run_cli(subcmd: str, env_overrides: dict[str, str], cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in ('EVENT_NAME', 'WORKFLOW_REF', 'BASE_SHA', 'HEAD_SHA',
                'CHANGES_RESULT', 'TESTS_REQUIRED', 'FRONTEND_REQUIRED',
                'WEB_RESULT', 'PYTEST_RESULT', 'FRONTEND_RESULT'):
        env.pop(key, None)
    env.update(env_overrides)
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), subcmd],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding='utf-8',
    )


def test_cli_detect_outputs_github_output_lines(tmp_path):
    assert SCRIPT_PATH.exists(), 'scripts/ci_changes.py가 존재해야 합니다'

    res_call = _run_cli('detect', {'EVENT_NAME': 'workflow_call'})
    assert res_call.returncode == 0
    assert res_call.stdout.splitlines() == ['tests=true', 'frontend=false']

    res_dispatch = _run_cli(
        'detect',
        {
            'EVENT_NAME': 'workflow_dispatch',
            'WORKFLOW_REF': 'vananaHope/VideoCabinet/.github/workflows/windows-tests.yml@refs/heads/main',
        },
    )
    assert res_dispatch.returncode == 0
    assert res_dispatch.stdout.splitlines() == ['tests=true', 'frontend=true']

    res_main_caller = _run_cli(
        'detect',
        {
            'EVENT_NAME': 'push',
            'WORKFLOW_REF': 'vananaHope/VideoCabinet/.github/workflows/main-tests.yml@refs/heads/main',
        },
    )
    assert res_main_caller.returncode == 0
    assert res_main_caller.stdout.splitlines() == ['tests=true', 'frontend=false']

    res_release_caller = _run_cli(
        'detect',
        {
            'EVENT_NAME': 'workflow_dispatch',
            'WORKFLOW_REF': 'vananaHope/VideoCabinet/.github/workflows/release.yml@refs/heads/main',
        },
    )
    assert res_release_caller.returncode == 0
    assert res_release_caller.stdout.splitlines() == ['tests=true', 'frontend=false']

    _init_repo(tmp_path)
    base_sha, head_sha = _make_pr_merge_commit(
        tmp_path,
        lambda repo: (repo / 'docs' / 'guide.md').write_text('# Docs only\n', encoding='utf-8'),
    )
    res_pr = _run_cli(
        'detect',
        {'EVENT_NAME': 'pull_request', 'BASE_SHA': base_sha, 'HEAD_SHA': head_sha},
        cwd=tmp_path,
    )
    assert res_pr.returncode == 0
    assert res_pr.stdout.splitlines() == ['tests=false', 'frontend=false']


def test_cli_gate_pass_and_fail_cases():
    assert SCRIPT_PATH.exists(), 'scripts/ci_changes.py가 존재해야 합니다'

    ok_docs = _run_cli('gate', {
        'CHANGES_RESULT': 'success',
        'TESTS_REQUIRED': 'false',
        'FRONTEND_REQUIRED': 'false',
        'WEB_RESULT': 'skipped',
        'PYTEST_RESULT': 'skipped',
        'FRONTEND_RESULT': 'skipped',
    })
    assert ok_docs.returncode == 0

    ok_code = _run_cli('gate', {
        'CHANGES_RESULT': 'success',
        'TESTS_REQUIRED': 'true',
        'FRONTEND_REQUIRED': 'false',
        'WEB_RESULT': 'success',
        'PYTEST_RESULT': 'success',
        'FRONTEND_RESULT': 'skipped',
    })
    assert ok_code.returncode == 0

    fail_changes = _run_cli('gate', {
        'CHANGES_RESULT': 'failure',
        'TESTS_REQUIRED': '',
        'FRONTEND_REQUIRED': '',
        'WEB_RESULT': 'skipped',
        'PYTEST_RESULT': 'skipped',
        'FRONTEND_RESULT': 'skipped',
    })
    assert fail_changes.returncode == 1
    assert 'Traceback' not in fail_changes.stderr

    fail_missing_flag = _run_cli('gate', {
        'CHANGES_RESULT': 'success',
        'TESTS_REQUIRED': '',
        'FRONTEND_REQUIRED': 'false',
        'WEB_RESULT': 'skipped',
        'PYTEST_RESULT': 'skipped',
        'FRONTEND_RESULT': 'skipped',
    })
    assert fail_missing_flag.returncode == 1

    fail_pytest = _run_cli('gate', {
        'CHANGES_RESULT': 'success',
        'TESTS_REQUIRED': 'true',
        'FRONTEND_REQUIRED': 'true',
        'WEB_RESULT': 'success',
        'PYTEST_RESULT': 'failure',
        'FRONTEND_RESULT': 'success',
    })
    assert fail_pytest.returncode == 1


def test_windows_tests_workflow_contract():
    doc = _load_yaml(WINDOWS_TESTS_YML)
    triggers = doc.get('on') or doc.get(True)

    assert 'pull_request' in triggers
    pr_trigger = triggers['pull_request']
    assert pr_trigger is None or (
        'paths-ignore' not in pr_trigger and 'paths' not in pr_trigger
    ), 'PR 필수 체크를 항상 완료하려면 pull_request에 paths-ignore/paths를 두지 않아야 함'
    assert 'workflow_dispatch' in triggers
    assert 'workflow_call' in triggers

    jobs = doc['jobs']
    assert {'changes', 'web', 'pytest', 'frontend', 'ci-gate'}.issubset(jobs)

    changes = jobs['changes']
    assert changes['runs-on'] == 'ubuntu-latest'
    assert set(changes['outputs']) == {'tests', 'frontend'}
    checkout_step = next(s for s in changes['steps'] if str(s.get('uses', '')).startswith('actions/checkout@'))
    assert (checkout_step.get('with') or {}).get('fetch-depth') == 0
    detect_step = next(s for s in changes['steps'] if s.get('id') == 'detect')
    assert set(detect_step['env']) >= {'EVENT_NAME', 'WORKFLOW_REF', 'BASE_SHA', 'HEAD_SHA'}
    assert detect_step['env']['WORKFLOW_REF'] == '${{ github.workflow_ref }}'
    assert 'scripts/ci_changes.py detect' in detect_step['run']

    web = jobs['web']
    assert web['needs'] == ['changes']
    assert web['if'] == "needs.changes.outputs.tests == 'true'"
    web_steps = web['steps']
    env_idx = next(i for i, s in enumerate(web_steps) if 'uv sync' in (s.get('run') or ''))
    ruff_idx = next(
        i for i, s in enumerate(web_steps)
        if '.venv/bin/ruff check' in (s.get('run') or '')
        and '.venv/bin/python scripts/check_ruff_baseline.py' in (s.get('run') or '')
    )
    node_idx = next(i for i, s in enumerate(web_steps) if '-m frontend_tools' in (s.get('run') or ''))
    assert env_idx < ruff_idx < node_idx

    pytest_job = jobs['pytest']
    assert pytest_job['needs'] == ['changes']
    assert pytest_job['if'] == "needs.changes.outputs.tests == 'true'"

    frontend_job = jobs['frontend']
    assert frontend_job['name'] == 'Frontend checks'
    assert frontend_job['needs'] == ['changes']
    assert frontend_job['if'] == "needs.changes.outputs.frontend == 'true'"
    assert frontend_job['permissions'] == {'contents': 'read'}
    assert frontend_job['uses'] == './.github/workflows/frontend.yml'

    gate = jobs['ci-gate']
    assert gate['name'] == 'PR checks'
    assert gate['needs'] == ['changes', 'web', 'pytest', 'frontend']
    assert gate['if'] == 'always()'
    assert gate['runs-on'] == 'ubuntu-latest'
    gate_step = next(s for s in gate['steps'] if 'scripts/ci_changes.py gate' in (s.get('run') or ''))
    assert set(gate_step['env']) == {
        'CHANGES_RESULT',
        'TESTS_REQUIRED',
        'FRONTEND_REQUIRED',
        'WEB_RESULT',
        'PYTEST_RESULT',
        'FRONTEND_RESULT',
    }


def test_frontend_workflow_contract():
    doc = _load_yaml(FRONTEND_YML)
    triggers = doc.get('on') or doc.get(True)

    assert 'pull_request' not in triggers, 'PR에서는 windows-tests.yml이 workflow_call로 호출해 중복 실행을 막는다'
    assert triggers['push']['branches'] == ['main']
    assert 'workflow_dispatch' in triggers
    assert 'workflow_call' in triggers


def _is_allowed_continue_on_error_step(path_name: str, scope: str, step: dict) -> bool:
    return (
        path_name == 'windows-tests.yml'
        and scope == 'pytest'
        and str(step.get('uses', '')).startswith('actions/download-artifact@')
        and (step.get('with') or {}).get('pattern') == 'web-build'
    )


def _assert_ci_workflow_safety_guards(path_name: str, doc: dict) -> None:
    for job_id, job in (doc.get('jobs') or {}).items():
        if isinstance(job, dict):
            assert job.get('continue-on-error') in (None, False, 'false'), f'{path_name}/{job_id}'
    for scope, step in _iter_steps(doc):
        if not _is_allowed_continue_on_error_step(path_name, scope, step):
            assert step.get('continue-on-error') in (None, False, 'false'), (
                f'{path_name}/{scope}/{step.get("name")}'
            )
        run_script = step.get('run')
        if isinstance(run_script, str):
            assert '${{' not in run_script, f'{path_name} ({scope}/{step.get("name")}): run 본문 보간 금지'


@pytest.mark.parametrize('path', [WINDOWS_TESTS_YML, FRONTEND_YML])
def test_ci_workflows_have_no_run_interpolation_secrets_or_continue_on_error(path: Path):
    doc = _load_yaml(path)
    raw = path.read_text(encoding='utf-8')
    assert not re.search(r'\bsecrets\s*(\.|\[)', raw, re.IGNORECASE)
    assert not re.search(r'\bgithub\s*\.\s*token\b', raw, re.IGNORECASE)
    _assert_ci_workflow_safety_guards(path.name, doc)


@pytest.mark.parametrize('mutation', ['pytest_run_step', 'fallback_step', 'pytest_job', 'frontend_step'])
def test_ci_workflow_continue_on_error_guard_rejects_other_steps_and_jobs(mutation: str):
    if mutation == 'frontend_step':
        doc = copy.deepcopy(_load_yaml(FRONTEND_YML))
        next(iter(doc['jobs'].values()))['steps'][0]['continue-on-error'] = True
        with pytest.raises(AssertionError):
            _assert_ci_workflow_safety_guards(FRONTEND_YML.name, doc)
        return

    doc = copy.deepcopy(_load_yaml(WINDOWS_TESTS_YML))
    if mutation == 'pytest_job':
        doc['jobs']['pytest']['continue-on-error'] = True
    elif mutation == 'pytest_run_step':
        step = next(s for s in doc['jobs']['pytest']['steps'] if s.get('name') == 'pytest')
        step['continue-on-error'] = True
    elif mutation == 'fallback_step':
        _, _, fallback_step = _find_pytest_web_steps(doc)
        fallback_step['continue-on-error'] = True

    with pytest.raises(AssertionError):
        _assert_ci_workflow_safety_guards(WINDOWS_TESTS_YML.name, doc)


def _find_pytest_web_steps(doc: dict) -> tuple[dict, dict, dict]:
    steps = doc['jobs']['pytest']['steps']
    cache_idx, cache_step = next(
        (i, s)
        for i, s in enumerate(steps)
        if str(s.get('uses', '')).startswith('actions/cache/restore@')
        and (s.get('with') or {}).get('path') == 'src/my_video_manager/web'
    )
    download_idx, download_step = next(
        (i, s)
        for i, s in enumerate(steps)
        if str(s.get('uses', '')).startswith('actions/download-artifact@')
        and (s.get('with') or {}).get('pattern') == 'web-build'
    )
    fallback_idx, fallback_step = next(
        (i, s)
        for i, s in enumerate(steps)
        if i > download_idx
        and s.get('working-directory') == 'frontend'
        and 'npm' in (s.get('run') or '')
    )
    assert cache_idx < download_idx < fallback_idx
    return cache_step, download_step, fallback_step


def _resolve_gha_env(env_map: dict, context: dict[str, str]) -> dict[str, str]:
    resolved: dict[str, str] = {}
    for key, value in env_map.items():
        def replace(match: re.Match[str]) -> str:
            expr = match.group(1).strip()
            assert expr in context, f'지원하지 않는 워크플로 env 표현식: {expr}'
            return context[expr]

        resolved[key] = re.sub(r'\$\{\{\s*(.+?)\s*\}\}', replace, str(value))
    return resolved


def _run_web_fallback_step(
    tmp_path: Path,
    cache_step: dict,
    download_step: dict,
    fallback_step: dict,
    *,
    cache_hit: str,
    download_outcome: str,
    preseed_files: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
    shell = shutil.which('pwsh') or shutil.which('powershell')
    if shell is None:
        if sys.platform == 'win32':
            pytest.fail('Windows에서 PowerShell(pwsh/powershell)을 찾을 수 없습니다')
        pytest.skip('PowerShell 필요')

    workspace = tmp_path / 'repo'
    frontend_dir = workspace / 'frontend'
    web_dir = workspace / 'src' / 'my_video_manager' / 'web'
    bin_dir = tmp_path / 'fake-bin'
    log_file = tmp_path / 'npm-calls.log'
    frontend_dir.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)

    if preseed_files is not None:
        web_dir.mkdir(parents=True, exist_ok=True)
        for rel_path, content in preseed_files.items():
            target = web_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding='utf-8')

    if os.name == 'nt':
        fake_npm = bin_dir / 'npm.cmd'
        fake_npm.write_text(
            '@echo off\r\n'
            'echo %*>>"%FAKE_NPM_LOG%"\r\n'
            'if "%1"=="run" if "%2"=="build" (\r\n'
            '  if not exist "..\\src\\my_video_manager\\web" mkdir "..\\src\\my_video_manager\\web"\r\n'
            '  echo fresh-build>"..\\src\\my_video_manager\\web\\index.html"\r\n'
            ')\r\n'
            'exit /b 0\r\n',
            encoding='ascii',
        )
    else:
        fake_npm = bin_dir / 'npm'
        fake_npm.write_text(
            '#!/bin/sh\n'
            'echo "$@" >> "$FAKE_NPM_LOG"\n'
            'if [ "$1" = "run" ] && [ "$2" = "build" ]; then\n'
            '  mkdir -p ../src/my_video_manager/web\n'
            '  echo "fresh-build" > ../src/my_video_manager/web/index.html\n'
            'fi\n',
            encoding='utf-8',
        )
        fake_npm.chmod(0o755)

    context: dict[str, str] = {}
    cache_id = cache_step.get('id')
    if cache_id:
        context[f'steps.{cache_id}.outputs.cache-hit'] = cache_hit
    download_id = download_step.get('id')
    if download_id:
        context[f'steps.{download_id}.outcome'] = download_outcome
        # continue-on-error: true에서는 outcome이 failure여도 conclusion은 success가 된다.
        context[f'steps.{download_id}.conclusion'] = 'skipped' if download_outcome == 'skipped' else 'success'

    script_file = tmp_path / 'fallback.ps1'
    script_file.write_text(fallback_step['run'], encoding='utf-8-sig')
    wrapper_file = tmp_path / 'run-fallback.ps1'
    wrapper_file.write_text(
        'param([Parameter(Mandatory)][string]$ScriptPath)\n'
        "$ErrorActionPreference = 'Stop'\n"
        '$utf8 = [System.Text.UTF8Encoding]::new($false)\n'
        '[Console]::OutputEncoding = $utf8\n'
        '$OutputEncoding = $utf8\n'
        '& $ScriptPath\n'
        'if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { exit $LASTEXITCODE }\n',
        encoding='utf-8-sig',
    )

    env = os.environ.copy()
    env['PATH'] = str(bin_dir) + os.pathsep + env.get('PATH', '')
    env['FAKE_NPM_LOG'] = str(log_file)
    env.update(_resolve_gha_env(fallback_step.get('env') or {}, context))

    result = subprocess.run(
        [shell, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(wrapper_file), str(script_file)],
        cwd=frontend_dir,
        env=env,
        capture_output=True,
        text=True,
        encoding='utf-8',
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    calls = [line.strip() for line in log_file.read_text(encoding='utf-8').splitlines() if line.strip()] if log_file.exists() else []
    return result, calls, web_dir


def test_windows_tests_web_artifact_download_is_non_fatal_for_pytest_shard():
    doc = _load_yaml(WINDOWS_TESTS_YML)
    _, download_step, fallback_step = _find_pytest_web_steps(doc)

    assert download_step.get('continue-on-error') is True, (
        'web-build 아티팩트 다운로드 실패(동시 업로드 경합 등)로 pytest 조각 job이 중단되면 안 됨'
    )
    assert isinstance(download_step.get('id'), str) and download_step['id'].strip(), (
        '후속 폴백 스텝이 다운로드 outcome을 판별할 수 있도록 id가 필요함'
    )
    assert not fallback_step.get('if'), (
        '다운로드 실패 후에도 직접 빌드 폴백 스텝이 항상 실행되어야 함'
    )


def test_windows_tests_web_fallback_rebuilds_cleanly_on_download_failure(tmp_path):
    doc = _load_yaml(WINDOWS_TESTS_YML)
    cache_step, download_step, fallback_step = _find_pytest_web_steps(doc)

    res_partial, calls_partial, web_partial = _run_web_fallback_step(
        tmp_path / 'partial_failure',
        cache_step,
        download_step,
        fallback_step,
        cache_hit='',
        download_outcome='failure',
        preseed_files={'index.html': 'partial', 'stale.tmp': 'corrupt'},
    )
    assert res_partial.returncode == 0, res_partial.stderr
    ci_idx = next((i for i, c in enumerate(calls_partial) if c.startswith('ci')), None)
    build_idx = next((i for i, c in enumerate(calls_partial) if c == 'run build'), None)
    assert ci_idx is not None and build_idx is not None and ci_idx < build_idx, (
        f'다운로드 실패 시 부분 index.html을 재사용하지 않고 npm ci + npm run build를 실행해야 함: {calls_partial}'
    )
    assert not (web_partial / 'stale.tmp').exists(), '부분 다운로드로 남은 기존 파일이 정리되어야 함'
    assert 'fresh-build' in (web_partial / 'index.html').read_text(encoding='utf-8')
    partial_log = res_partial.stdout + res_partial.stderr
    assert '::warning::' in partial_log and '웹 셸' in partial_log, (
        f'다운로드 실패 후 폴백 전환 로그가 남아야 함: {partial_log!r}'
    )

    res_empty_fail, calls_empty_fail, web_empty_fail = _run_web_fallback_step(
        tmp_path / 'empty_failure',
        cache_step,
        download_step,
        fallback_step,
        cache_hit='',
        download_outcome='failure',
        preseed_files=None,
    )
    assert res_empty_fail.returncode == 0, res_empty_fail.stderr
    assert any(c.startswith('ci') for c in calls_empty_fail)
    assert 'run build' in calls_empty_fail
    assert 'fresh-build' in (web_empty_fail / 'index.html').read_text(encoding='utf-8')
    empty_fail_log = res_empty_fail.stdout + res_empty_fail.stderr
    assert '::warning::' in empty_fail_log and '웹 셸' in empty_fail_log, (
        f'다운로드 실패 후 폴백 전환 로그가 남아야 함: {empty_fail_log!r}'
    )

    res_cache, calls_cache, web_cache = _run_web_fallback_step(
        tmp_path / 'cache_hit',
        cache_step,
        download_step,
        fallback_step,
        cache_hit='true',
        download_outcome='skipped',
        preseed_files={'index.html': 'cached', 'asset.js': 'ok'},
    )
    assert res_cache.returncode == 0, res_cache.stderr
    assert calls_cache == []
    assert (web_cache / 'index.html').read_text(encoding='utf-8') == 'cached'
    assert (web_cache / 'asset.js').read_text(encoding='utf-8') == 'ok'

    res_ok, calls_ok, web_ok = _run_web_fallback_step(
        tmp_path / 'download_ok',
        cache_step,
        download_step,
        fallback_step,
        cache_hit='',
        download_outcome='success',
        preseed_files={'index.html': 'artifact', 'asset.js': 'ok'},
    )
    assert res_ok.returncode == 0, res_ok.stderr
    assert calls_ok == []
    assert (web_ok / 'index.html').read_text(encoding='utf-8') == 'artifact'
    assert (web_ok / 'asset.js').read_text(encoding='utf-8') == 'ok'

    res_none, calls_none, web_none = _run_web_fallback_step(
        tmp_path / 'download_empty',
        cache_step,
        download_step,
        fallback_step,
        cache_hit='',
        download_outcome='success',
        preseed_files=None,
    )
    assert res_none.returncode == 0, res_none.stderr
    assert any(c.startswith('ci') for c in calls_none)
    assert 'run build' in calls_none
    assert 'fresh-build' in (web_none / 'index.html').read_text(encoding='utf-8')
