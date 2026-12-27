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

    notes = tmp_path / 'docs/releases/v1.4.0.md'
    notes.parent.mkdir(parents=True)
    notes.write_bytes((Path(__file__).resolve().parents[1] / 'docs/releases/v1.4.0.md').read_bytes())

    def commit(subject='c', version=None):
        if version:
            Path('pyproject.toml').write_text(f'[project]\nversion = "{version}"\n', encoding='utf-8')
            git('add', 'pyproject.toml')
        git('commit', '--allow-empty', '-m', subject)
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
        return self.releases if paginate else None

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


@pytest.mark.parametrize('spoil', [
    lambda path, commit: path.unlink(),
    lambda path, commit: path.write_text('- 커밋 제목', encoding='utf-8'),
    lambda path, commit: commit('글에 없는 변경 (#9999)'),
])
def test_missing_or_incomplete_release_notes_stop_before_tagging(tool, repo, spoil):
    repo[1]()
    spoil(Path('docs/releases/v1.4.0.md'), repo[1])
    github = GitHub()
    with pytest.raises(ValueError, match='v1.4.0.md'):
        start(tool, '1.4.0', github)
    assert github.posts == []


def test_notes_fixed_after_the_version_commit_start_the_release(tool, repo, tmp_path):
    """글만 보완한 PR도 병합될 때 번호가 붙는다. 글에 미리 자기 번호를 쓰지 않아도 된다."""
    import release_metadata
    git, commit = repo
    commit('버전을 1.4.0으로 올림 (#9998)', version='1.4.0')
    git('add', 'docs/releases/v1.4.0.md')
    head, github = commit('릴리스 글 보완 (#9999)'), GitHub()
    start(tool, '1.4.0', github)
    assert github.posts[0][1]['object'] == head
    assert github.posts[-1] == DISPATCH

    setup, output = tmp_path / 'setup.exe', tmp_path / 'result.md'
    setup.write_bytes(b'setup')
    assert release_metadata.main(['notes', '--version', '1.4.0', '--setup', str(setup), '--output', str(output)]) == 0
    prep = output.read_text(encoding='utf-8').split('### 📦 릴리스 준비')[1]
    assert '버전을 1.4.0으로 올림 in https://github.com/vananaHope/VideoCabinet/pull/9998' in prep
    assert '릴리스 글 보완 in https://github.com/vananaHope/VideoCabinet/pull/9999' in prep


def test_fixing_notes_and_code_still_requires_listing_the_pull_request(tool, repo):
    git, commit = repo
    commit('버전 변경 (#9998)', version='1.4.0')
    Path('app.py').write_text('print(1)')
    git('add', 'docs/releases/v1.4.0.md', 'app.py')
    commit('릴리스 글과 앱 보완 (#9999)')
    github = GitHub()
    with pytest.raises(ValueError, match='9999'):
        start(tool, '1.4.0', github)
    assert github.posts == []
