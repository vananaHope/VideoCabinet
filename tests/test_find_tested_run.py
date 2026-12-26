"""main 검사를 건너뛰어도 되는 PR 실행만 고른다. 확실하지 않으면 다시 돌린다."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('find_tested_run', ROOT / 'scripts/find_tested_run.py')
finder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(finder)

REPOSITORY = 'vananaHope/VideoCabinet'
GOOD = {'conclusion': 'success', 'event': 'pull_request', 'path': '.github/workflows/windows-tests.yml',
        'head_repository': {'full_name': REPOSITORY}, 'html_url': 'https://example.invalid/runs/7'}


def find(run, *, caches=('tools-key',)):
    def api(path, **query):
        if path == 'actions/caches':
            assert query == {'key': 'tools-key', 'ref': 'refs/heads/main'}
            return {'actions_caches': [{'key': key} for key in caches]}
        if path == 'actions/artifacts':
            assert query['name'] == 'pytest-results-tree-1'
            return {'artifacts': [{'workflow_run': {'id': 7}}] if run else []}
        assert path == 'actions/runs/7'
        return run

    return finder.tested_run('tree', 'tools-key', REPOSITORY, api=api)[0]


def test_passed_pull_request_run_of_the_same_tree_is_reused():
    assert find(GOOD) == 'https://example.invalid/runs/7'


@pytest.mark.parametrize('run', [
    None,
    {**GOOD, 'conclusion': 'failure'},
    {**GOOD, 'conclusion': None},
    {**GOOD, 'event': 'workflow_dispatch'},
    {**GOOD, 'path': '.github/workflows/other.yml'},
    {**GOOD, 'head_repository': {'full_name': 'someone/VideoCabinet'}},
    {**GOOD, 'head_repository': None},
], ids=['없음', '실패', '도는 중', '수동 실행', '다른 워크플로', '포크', '지워진 포크'])
def test_anything_else_runs_the_tests_again(run):
    assert find(run) is None


@pytest.mark.parametrize('caches', [(), ('tools-key-older',)])
def test_missing_main_cache_runs_the_tests_to_save_it(caches):
    assert find(GOOD, caches=caches) is None


@pytest.mark.parametrize('error', [KeyError('workflow_run'), TypeError('null'),
                                   finder.subprocess.CalledProcessError(1, 'gh', stderr='HTTP 502')],
                         ids=['빠진 값', 'null', 'API 오류'])
def test_lookup_error_runs_the_tests_again(monkeypatch, capsys, error):
    def fail(*args):
        raise error

    monkeypatch.setattr(finder, 'tested_run', fail)
    monkeypatch.setenv('CACHE_KEY', 'tools-key')
    monkeypatch.setenv('GITHUB_REPOSITORY', REPOSITORY)
    finder.main()
    assert capsys.readouterr().out == 'run=\n'
