"""docs/releases의 글이 공개할 수 있는 형식인지와, 빌드한 뒤 채우는 값을 확인한다."""
import hashlib
import importlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PULL = 'https://github.com/vananaHope/VideoCabinet/pull'


@pytest.fixture
def tool(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'scripts'))
    return importlib.import_module('release_notes')


@pytest.fixture
def written():
    return (ROOT / 'docs/releases/v1.4.0.md').read_text(encoding='utf-8')


def test_current_version_has_publishable_notes(tool, monkeypatch):
    """버전을 올린 PR에서 글을 빠뜨리면 병합 전에 여기서 실패한다."""
    from release_metadata import pyproject_version
    text = (ROOT / tool.notes_path(pyproject_version(ROOT / 'pyproject.toml'))).read_text(encoding='utf-8')
    assert tool.problems(text) == []


@pytest.mark.parametrize('before, after', [
    ('### 이전 릴리스', '### 지난 릴리스'),
    ('{{checksums}}\n', ''),
    ('{{install}}', '{{install}}\n{{size}}'),
    ('{{install}}', '{{install}}\n중복 {{install}}'),
    ('{{install}}', '설치 방법은 {{install}}'),
    ('## 말로', '# 말로'),
    ('- 🔎', '<!-- 설명 -->\n- 🔎'),
])
def test_notes_that_differ_from_the_earlier_format_are_refused(tool, written, before, after):
    assert before in written
    assert tool.problems(written.replace(before, after, 1))


def test_every_merged_pull_request_must_be_listed(tool, written):
    listed, missing = '장면 검색 (#543) (#572)', '빠진 변경 (#543) (#9999)'
    assert tool.problems(written, [listed, 'PR 없는 커밋']) == []
    assert missing in tool.problems(written, [listed, missing])[0]


def test_links_outside_whats_changed_do_not_count(tool, written):
    missing = '누락된 변경 (#9999)'
    linked = written.replace('### 이전 릴리스', f'{PULL}/9999\n\n### 이전 릴리스')
    assert tool.problems(linked, [missing]) == [f"What's Changed에 없는 PR: {missing}"]


def test_installation_and_checksums_must_be_in_the_install_section(tool, written):
    misplaced = written.replace('{{checksums}}', '').replace('{{release_prep}}', '{{checksums}}\n{{release_prep}}')
    assert tool.problems(misplaced)


def test_notes_fix_already_listed_is_not_repeated(tool, written, tmp_path):
    setup = tmp_path / 'setup.exe'
    setup.write_bytes(b'setup')
    text = tool.render(written, version='1.4.0', previous_tag='v1.3.0', version_subject='버전 변경 (#596)',
                       setup=setup, patch=None, notes_only=['이미 적은 변경 (#572)', 'PR 없는 커밋'])
    assert text.count(f'{PULL}/572') == 1
    assert 'PR 없는 커밋' not in text


def rendered(tool, written, tmp_path, *, patch):
    setup, patch_file = tmp_path / 'VideoCabinet-Setup-1.4.0.exe', tmp_path / 'VideoCabinet-Patch-1.4.0.exe'
    setup.write_bytes(b's' * 3 * 2 ** 20)
    patch_file.write_bytes(b'p' * 2 ** 20)
    text = tool.render(written, version='1.4.0', previous_tag='v1.3.0', version_subject='버전을 1.4.0으로 올림 (#596)',
                       setup=setup, patch=patch_file if patch else None)
    assert '{{' not in text
    assert text.count(hashlib.sha256(setup.read_bytes()).hexdigest()) == 1
    assert '(`3,145,728` bytes · `3.00 MiB`)' in text
    assert text.rstrip().endswith(
        f'- 버전을 1.4.0으로 올림 in {PULL}/596\n\n'
        '**Full Changelog**: https://github.com/vananaHope/VideoCabinet/compare/v1.3.0...v1.4.0')
    return text, hashlib.sha256(patch_file.read_bytes()).hexdigest()


def test_full_install_only_release_does_not_offer_a_patch(tool, written, tmp_path):
    text, _ = rendered(tool, written, tmp_path, patch=False)
    assert '모든 사용자 (전체 설치)' in text and 'VideoCabinet-Patch' not in text


def test_patch_release_offers_both_files_with_their_hashes(tool, written, tmp_path):
    text, patch_hash = rendered(tool, written, tmp_path, patch=True)
    assert '`VideoCabinet-Patch-1.4.0.exe`, `1.00 MiB`' in text and patch_hash in text
    assert '모든 사용자 (전체 설치)' not in text
