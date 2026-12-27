"""docs/releases/vX.Y.Z.md에 쓴 릴리스 글을 검사하고, 빌드한 뒤에야 아는 값을 채운다."""
from collections.abc import Sequence
from pathlib import Path
import re

from bundle_fingerprint import file_sha256
from my_video_manager.app_version import RELEASE_REPOSITORY

NOTES_DIRECTORY = Path('docs/releases')
REPOSITORY_URL = f'https://github.com/{RELEASE_REPOSITORY}'
# v1.1.0부터 v1.3.0까지의 글에 모두 있던 제목이다.
CHANGES = "## What's Changed"
LAYOUT = ('### 이번 릴리스의 새로운 기능', '### 이전 릴리스', '### 버그 수정 및 개선', '### 설치 및 업데이트 안내',
          '{{install}}', '{{checksums}}', '---', CHANGES, '{{release_prep}}')
PLACEHOLDERS = tuple(item for item in LAYOUT if item.startswith('{{'))


def notes_path(version: str) -> Path:
    return NOTES_DIRECTORY / f'v{version}.md'


def pull_request_number(subject: str) -> str | None:
    found = re.search(r'\(#(\d+)\)$', subject)
    return found and found[1]


def _listed_pull_requests(text: str) -> set[str]:
    lines = text.splitlines()
    if CHANGES not in lines:
        return set()
    changes = '\n'.join(lines[lines.index(CHANGES) + 1:])
    return set(re.findall(rf'{re.escape(REPOSITORY_URL)}/pull/(\d+)\b', changes))


def problems(text: str, subjects: Sequence[str] = ()) -> list[str]:
    """글을 그대로 공개할 수 없는 까닭. subjects는 릴리스 준비에 자동으로 들어갈 커밋을 뺀 제목이다."""
    lines = text.splitlines()
    found = []
    if not lines or not lines[0].startswith('## ') or not lines[0][3:].strip():
        found.append('첫 줄이 `## 헤드라인`이 아님')
    found += [f'빠진 제목: {item}' for item in LAYOUT if item not in PLACEHOLDERS and item not in lines]
    present = [lines.index(item) for item in LAYOUT if item in lines]
    if present != sorted(present):
        found.append('제목 또는 자리표시 순서가 이전 릴리스와 다름')
    found += [f'{name}은 한 줄에 하나만 있어야 함' for name in PLACEHOLDERS if name not in lines or text.count(name) != 1]
    found += [f'모르는 자리표시: {name}' for name in sorted(set(re.findall(r'\{\{.*?\}\}', text)) - set(PLACEHOLDERS))]
    if '<!--' in text:
        found.append('틀의 설명 주석이 남아 있음')
    listed = _listed_pull_requests(text)
    found += [f"What's Changed에 없는 PR: {subject}" for subject in subjects
              if (number := pull_request_number(subject)) and number not in listed]
    return found


def _mib(path: Path) -> str:
    return f'{path.stat().st_size / 2 ** 20:.2f} MiB'


def _prep_item(subject: str) -> str:
    number = pull_request_number(subject)
    if not number:
        return f'- {subject}'
    title = subject.removesuffix(f' (#{number})')
    return f'- {title} in {REPOSITORY_URL}/pull/{number}'


def render(text: str, *, version: str, previous_tag: str, version_subject: str | None, setup: Path, patch: Path | None,
           notes_only: Sequence[str] = ()) -> str:
    setup_file = f'**`{setup.name}` (`{_mib(setup)}`)**'
    if patch:
        install = (f'- **`{previous_tag}`에서 업데이트 (권장):** 앱 내 업데이트 확인을 통해 '
                   f'**경량 패치(`{patch.name}`, `{_mib(patch)}`)**로 빠르게 업데이트하거나 아래에서 직접 내려받아 실행하세요.\n'
                   f'- **신규 설치 또는 `{previous_tag}`보다 낮은 버전에서 업그레이드:** 아래 전체 설치 파일 {setup_file}를 '
                   f'내려받아 실행하세요. 경량 패치는 `{previous_tag}`과 런타임 구성이 같은 설치에만 적용됩니다.')
    else:
        install = (f'- **모든 사용자 (전체 설치):** 이번 버전은 경량 패치가 없어 전체 설치 파일로 한 번 설치해야 합니다. '
                   f'`{previous_tag}`에서는 앱 내 업데이트 확인으로 전체 설치 파일을 받아 업데이트하거나, 아래 {setup_file}를 '
                   '직접 내려받아 기존 설치 위에 덮어 설치하세요. 이후 런타임 지문이 같은 버전부터 다시 경량 패치를 쓸 수 있습니다.')
    files = ([('경량 패치', patch)] if patch else []) + [('전체 설치', setup)]
    checksums = '\n'.join(['- **다운로드 무결성 확인 (SHA-256):**'] + [
        f'  - {label}: `{path.name}` (`{path.stat().st_size:,}` bytes · `{_mib(path)}`) — `{file_sha256(path)}`'
        for label, path in files])
    listed = _listed_pull_requests(text)
    items = [_prep_item(version_subject or f'버전 {version}')]
    items.extend(_prep_item(subject) for subject in notes_only
                 if (number := pull_request_number(subject)) and number not in listed)
    prep = (f'### 📦 릴리스 준비\n\n*제품 버전을 `{version}`으로 올렸습니다.*\n\n'
            + '\n'.join(items)
            + f'\n\n**Full Changelog**: {REPOSITORY_URL}/compare/{previous_tag}...v{version}')
    for name, value in zip(PLACEHOLDERS, (install, checksums, prep)):
        text = text.replace(name, value)
    return text
