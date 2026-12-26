"""버전을 올린 커밋에서만 태그를 만들고 릴리스를 시작한다. 다시 돌려도 두 번 만들지 않는다."""
import importlib
from pathlib import Path
import subprocess

import pytest

REPOSITORY = 'owner/repository'


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    return importlib.import_module('start_release')


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def git(*arguments):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *arguments],
                       check=True, capture_output=True)

    def commit():
        git('commit', '--allow-empty', '-m', 'c')
        return subprocess.run(['git', 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()

    git('init')
    commit()
    git('tag', '-a', 'v1.3.0', '-m', 'old')
    git('tag', 'v1.4.0-rc1')
    return git, commit


class GitHub:
    def __init__(self, releases=b'[]'):
        self.releases = releases
        self.posts = []

    def api(self, endpoint, *, optional=False, paginate=False):
        return self.releases if paginate else None if optional else b'{}'

    def post(self, endpoint, payload):
        self.posts.append((endpoint.removeprefix(f'repos/{REPOSITORY}/'), payload))
        return {'sha': 'tag-object'}


def start(tool, version, github):
    return tool.start_release(version, repository=REPOSITORY, api=github.api, post=github.post)


DISPATCH = ('actions/workflows/release.yml/dispatches', {'ref': 'v1.4.0', 'inputs': {'dry_run': 'false'}})


def test_new_version_tags_this_commit_and_starts_the_release(tool, repo):
    head, github = repo[1](), GitHub()
    start(tool, '1.4.0', github)
    assert github.posts == [
        ('git/tags', {'tag': 'v1.4.0', 'message': '버전 1.4.0 릴리스', 'object': head, 'type': 'commit'}),
        ('git/refs', {'ref': 'refs/tags/v1.4.0', 'sha': 'tag-object'}),
        DISPATCH,
    ]


def test_unchanged_version_does_nothing(tool, repo):
    repo[1]()
    github = GitHub()
    start(tool, '1.3.0', github)
    assert github.posts == []


def test_rerun_after_only_the_tag_was_made_starts_the_release_without_a_second_tag(tool, repo):
    git, commit = repo
    commit()
    git('tag', '-a', 'v1.4.0', '-m', 'new')
    github = GitHub()
    start(tool, '1.4.0', github)
    assert github.posts == [DISPATCH]


def test_rerun_after_the_release_exists_is_refused(tool, repo):
    git, commit = repo
    commit()
    git('tag', '-a', 'v1.4.0', '-m', 'new')
    github = GitHub(b'[{"tag_name": "v1.4.0"}]')
    with pytest.raises(ValueError):
        start(tool, '1.4.0', github)
    assert github.posts == []


def test_lower_version_is_refused_before_tagging(tool, repo):
    repo[1]()
    github = GitHub()
    with pytest.raises(ValueError):
        start(tool, '1.2.9', github)
    assert github.posts == []
