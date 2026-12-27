"""Read previous GitHub metadata, plan patch assets, and sign before publication."""
import argparse
from collections.abc import Sequence
from dataclasses import asdict
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'src') not in sys.path:
    sys.path.insert(0, str(ROOT / 'src'))

from bundle_fingerprint import file_sha256, verify_bundle_fingerprint
from my_video_manager.app_version import RELEASE_REPOSITORY
import release_notes

MANIFEST_FILENAME = 'update-manifest.json'
# GitHub Actions actions/setup-python@v5가 설치하는 공식 python.org Windows 배포본 빌드 시그니처.
# uv 관리 배포본(python-build-standalone)은 sys.version과 OpenSSL DLL이 달라 runtime_fingerprint가 갈린다.
EXPECTED_PYTHON_BUILD_SIGNATURES = {
    '3.10.11': 'tags/v3.10.11:7d4cc5a',
}
FULL_INSTALL_NOTE = (
    '이번 버전은 전체 설치 파일로 한 번 설치해야 합니다. '
    '이후 런타임 지문이 같은 버전부터 패치를 사용할 수 있습니다.'
)


def version_tuple(value: str) -> tuple[int, ...]:
    if not re.fullmatch(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', value):
        raise ValueError('Release version must be X.Y.Z')
    return tuple(map(int, value.split('.')))


def validate_repository(repository: str) -> str:
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
        raise ValueError('Invalid GitHub repository')
    return repository


def pyproject_version(path: Path = Path('pyproject.toml')) -> str:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib
    data = tomllib.loads(path.read_text(encoding='utf-8'))
    version = data.get('project', {}).get('version')
    if not isinstance(version, str):
        raise ValueError('pyproject.toml project.version is missing')
    version_tuple(version)
    return version


def pinned_python_version(path: Path = Path('.python-version')) -> str:
    if not path.is_file():
        raise FileNotFoundError(f'.python-version file is missing: {path}')
    version = path.read_text(encoding='utf-8').strip()
    version_tuple(version)
    return version


def check_python_version(path: Path = Path('.python-version'), *, actual: str | None = None,
                         sys_version: str | None = None, allow_non_ci_build: bool = False) -> dict:
    expected = pinned_python_version(path)
    current = platform.python_version() if actual is None else actual.strip()
    if current != expected:
        raise ValueError(
            f'Python 버전이 .python-version({expected})과 다릅니다: 현재 {current}. '
            f'CI와 같은 패치 버전({expected})으로 .venv를 준비하세요.'
        )
    full_version = sys.version if sys_version is None else sys_version
    summary = (full_version.splitlines() or [''])[0] or '<empty>'
    expected_build = EXPECTED_PYTHON_BUILD_SIGNATURES.get(expected)
    if expected_build is None:
        if not allow_non_ci_build:
            raise ValueError(
                f'Python {expected}에 등록된 CI 공식 빌드 시그니처가 없습니다. '
                'EXPECTED_PYTHON_BUILD_SIGNATURES를 갱신하거나, 비상 전체 설치 전용 발행이면 -AllowDifferentPythonBuild를 지정하세요.'
            )
        ci_build_matched = False
    else:
        ci_build_matched = expected_build in full_version
    if not ci_build_matched and not allow_non_ci_build:
        raise ValueError(
            f'Python {expected} 배포본이 CI 공식 python.org 빌드({expected_build})와 다릅니다: {summary}. '
            'uv 관리 배포본 등은 runtime_fingerprint가 달라 패치 호환이 끊깁니다. '
            '공식 python.org 3.10.11을 사용하거나, 비상 전체 설치 전용 발행이면 -AllowDifferentPythonBuild를 지정하세요.'
        )
    return {
        'expected': expected,
        'actual': current,
        'expected_build': expected_build,
        'ci_build_matched': ci_build_matched,
        'matched': True,
    }


def check_junit_no_skips(junit_path: Path) -> dict:
    if not junit_path.is_file():
        raise FileNotFoundError(f'JUnit report not found: {junit_path}')
    root = ET.fromstring(junit_path.read_text(encoding='utf-8'))
    suites = [root] if root.tag == 'testsuite' else list(root.findall('.//testsuite'))
    if not suites:
        raise ValueError(f'No testsuite entries found in JUnit report: {junit_path}')
    tests = sum(int(suite.attrib.get('tests', 0)) for suite in suites)
    skipped = sum(int(suite.attrib.get('skipped', 0)) for suite in suites)
    skipped_elements = len(root.findall('.//testcase/skipped'))
    skipped = max(skipped, skipped_elements)
    failures = sum(int(suite.attrib.get('failures', 0)) for suite in suites)
    errors = sum(int(suite.attrib.get('errors', 0)) for suite in suites)
    if tests <= 0:
        raise ValueError(f'JUnit report contains no executed tests: {junit_path}')
    if skipped > 0:
        raise ValueError(f'JUnit report contains {skipped} skipped test(s); skips are forbidden in release builds')
    if failures > 0 or errors > 0:
        raise ValueError(f'JUnit report contains failures={failures}, errors={errors}')
    return {'tests': tests, 'skipped': skipped, 'failures': failures, 'errors': errors}


def gh_api(endpoint: str, *, optional: bool = False, binary: bool = False,
           paginate: bool = False) -> bytes | None:
    """Only an explicit HTTP 404 may mean absence; other failures stop release."""
    command = ['gh', 'api', endpoint, '--hostname', 'github.com']
    if paginate:
        command += ['--paginate', '--slurp']
    else:
        command += ['-H', 'Accept: application/octet-stream'] if binary else ['--include']
    result = subprocess.run(command, capture_output=True, timeout=60)
    if binary:
        if result.returncode:
            raise ValueError('Previous release asset download failed')
        return result.stdout
    if paginate:
        if result.returncode:
            raise ValueError('Previous release lookup failed (connection, permission or HTTP error)')
        return result.stdout
    parts = re.split(br'\r?\n\r?\n', result.stdout, maxsplit=1)
    header = parts[0]
    if optional and re.match(br'HTTP/\S+\s+404\b', header):
        return None
    if result.returncode or len(parts) != 2 or not re.match(br'HTTP/\S+\s+200\b', header):
        raise ValueError('Previous release lookup failed (connection, permission or HTTP error)')
    return parts[1]


def read_previous_manifest(data: bytes, signature: bytes | None):
    if signature is None:
        raise ValueError('Previous manifest signature is missing')
    from my_video_manager.update_manifest import verify_manifest
    # Verification MUST precede parsing, using only the application's pinned key.
    return verify_manifest(data, signature)


def previous_release(repository: str, version: str, *, api=gh_api, allow_equal: bool = False) -> dict:
    target = version_tuple(version)
    validate_repository(repository)
    empty = {'tag': None, 'runtime_fingerprint': None, 'authentication': 'none',
             'reason': '이전 Release 없음: 첫 릴리스로 취급'}
    data = api(f'repos/{repository}/releases/latest', optional=True)
    if data is None:
        return empty
    release = json.loads(data)
    tag = release['tag_name']
    if not isinstance(tag, str) or not tag.startswith('v'):
        raise ValueError('Previous release tag must be vX.Y.Z')
    previous_ver = version_tuple(tag[1:])
    if previous_ver > target or (not allow_equal and previous_ver == target):
        raise ValueError('Previous release version must be lower than the new version')
    if release['draft'] or release['prerelease']:
        raise ValueError('Previous release must be a published stable release')
    empty['tag'] = tag
    assets = {asset['name']: asset['id'] for asset in release['assets']}
    if MANIFEST_FILENAME not in assets:
        return {**empty, 'reason': '이전 매니페스트 없음: 첫 릴리스로 취급'}
    if MANIFEST_FILENAME + '.sig' not in assets:
        return {**empty, 'authentication': 'invalid',
                'reason': '패치 불가(이전 매니페스트 서명 없음): 전체 설치만 발행'}

    def download(name: str) -> bytes:
        asset_id = assets[name]
        if type(asset_id) is not int or asset_id <= 0:
            raise ValueError('Invalid release asset ID')
        return api(f'repos/{repository}/releases/assets/{asset_id}', binary=True)

    # Transport failure is not an unsigned legacy release or an absent manifest.
    manifest_data = download(MANIFEST_FILENAME)
    signature = download(MANIFEST_FILENAME + '.sig')
    try:
        manifest = read_previous_manifest(manifest_data, signature)
        if manifest.version != tag[1:]:
            raise ValueError('Manifest version does not match release tag')
    except (ValueError, TypeError, KeyError, RecursionError):
        return {**empty, 'authentication': 'invalid',
                'reason': '패치 불가(이전 매니페스트 검증 실패): 전체 설치만 발행'}
    return {'tag': tag, 'runtime_fingerprint': manifest.runtime_fingerprint,
            'authentication': 'verified',
            'reason': '이전 매니페스트 서명 검증 완료'}


def check_release_absent(repository: str, tag: str, *, api=gh_api, include_drafts: bool = False) -> dict:
    """Confirm no published (and optionally draft) release exists for the given tag."""
    validate_repository(repository)
    if not isinstance(tag, str) or not tag.startswith('v'):
        raise ValueError('Release tag must be vX.Y.Z')
    version_tuple(tag[1:])
    api(f'repos/{repository}')
    existing = api(f'repos/{repository}/releases/tags/{tag}', optional=True)
    if existing is not None:
        raise ValueError(f'이미 있는 Release입니다: {tag}')
    if include_drafts:
        releases_data = api(f'repos/{repository}/releases?per_page=100', paginate=True)
        if not releases_data or not releases_data.strip():
            raise ValueError('Invalid GitHub releases response format: empty payload')
        parsed = json.loads(releases_data)
        if not isinstance(parsed, list):
            raise ValueError('Invalid GitHub releases response format: expected JSON list')
        if parsed:
            all_pages = all(isinstance(item, list) for item in parsed)
            all_objects = all(isinstance(item, dict) for item in parsed)
            if not all_pages and not all_objects:
                raise ValueError('Invalid GitHub releases entry format: expected uniform list of objects or pages')
            releases = []
            if all_pages:
                for page in parsed:
                    if not all(isinstance(entry, dict) for entry in page):
                        raise ValueError('Invalid GitHub releases page format: expected list of objects')
                    releases.extend(page)
            else:
                releases = parsed
        else:
            releases = []
        for entry in releases:
            if not isinstance(entry.get('tag_name'), str):
                raise ValueError('Invalid GitHub releases entry format: missing string tag_name')
        if any(entry['tag_name'] == tag for entry in releases):
            raise ValueError(f'이미 있는 Release(초안 포함)입니다: {tag}')
    return {'repository': repository, 'tag': tag, 'absent': True, 'checked_drafts': include_drafts}


def _git(arguments: Sequence[str], *, repo: Path | None = None, run=subprocess.run) -> subprocess.CompletedProcess:
    command = ['git']
    if repo is not None:
        command += ['-C', str(repo)]
    command += list(arguments)
    return run(command, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60)


def previous_version_tag(version: str, *, repo: Path | None = None, ref: str = 'HEAD',
                         run=subprocess.run) -> str | None:
    """Find the highest merged vX.Y.Z tag strictly lower than the target version."""
    target = version_tuple(version)
    result = _git(['tag', '--merged', ref, '--sort=-version:refname', '--list', 'v[0-9]*'], repo=repo, run=run)
    if result.returncode:
        raise ValueError(f'Failed to list git tags: {result.stderr.strip()}')
    for line in result.stdout.splitlines():
        candidate = line.strip()
        if not candidate.startswith('v'):
            continue
        try:
            candidate_ver = version_tuple(candidate[1:])
        except ValueError:
            continue
        if candidate_ver < target:
            return candidate
    return None


def collect_release_subjects(version: str, *, repo: Path | None = None, ref: str = 'HEAD',
                             extra_subjects: Sequence[str] = (), previous_tag: str | None = None,
                             run=subprocess.run) -> dict:
    previous_tag = previous_tag or previous_version_tag(version, repo=repo, ref=ref, run=run)
    git_range = f'{previous_tag}..{ref}' if previous_tag else ref
    # 제목 앞의 NUL로 커밋을 구분한다. 이름을 바꾼 파일은 삭제와 추가 모두 보여야 글만 고친 PR로 오인하지 않는다.
    result = _git(['-c', 'i18n.logOutputEncoding=utf-8', 'log', '--reverse', '--format=%x00%s',
                   '--name-only', '--no-renames', git_range],
                  repo=repo, run=run)
    if result.returncode:
        raise ValueError(f'Failed to read git commit subjects: {result.stderr.strip()}')
    subjects, notes_only = [], []
    for record in result.stdout.split('\0')[1:]:
        subject, *paths = record.splitlines()
        subjects.append(subject)
        if [p for p in paths if p] == [release_notes.notes_path(version).as_posix()]:
            notes_only.append(subject)
    subjects.extend(item for item in extra_subjects if item)
    # 버전을 올린 뒤 글만 고친 커밋이 따라올 수 있어, 마지막 커밋이 아니라 버전 줄을 바꾼 커밋을 찾는다.
    bump = _git(['-c', 'i18n.logOutputEncoding=utf-8', 'log', '-1', '--format=%s', '-G^version = ', git_range,
                 '--', 'pyproject.toml'], repo=repo, run=run)
    if bump.returncode:
        raise ValueError(f'Failed to find the version commit: {bump.stderr.strip()}')
    return {'previous_tag': previous_tag, 'range': git_range, 'subjects': subjects,
            'version_subject': bump.stdout.strip() or None, 'notes_only': notes_only}


def check_release_notes(repository: str, version: str, *, api=gh_api) -> None:
    """docs/releases의 글이 없거나 마지막 공개 버전 뒤의 PR이 빠졌으면 ValueError."""
    path = release_notes.notes_path(version)
    if not path.is_file():
        raise ValueError(f'{path}가 없습니다. docs/release.md의 "릴리스 글 쓰기"를 보고 쓰세요.')
    latest = api(f'repos/{repository}/releases/latest', optional=True)
    collected = collect_release_subjects(version, previous_tag=json.loads(latest)['tag_name'] if latest else None)
    # 글만 보완한 PR도 병합되면 번호가 붙는다. 자기 번호를 미리 적을 필요 없이 릴리스 준비에 함께 넣는다.
    automatic = {collected['version_subject'], *collected['notes_only']}
    changes = [subject for subject in collected['subjects'] if subject not in automatic]
    if found := release_notes.problems(path.read_text(encoding='utf-8'), changes):
        raise ValueError(f'{path}: ' + ', '.join(found))


def format_release_notes(subjects: Sequence[str], *, patch_available: bool | None) -> dict:
    """Build release notes markdown from commit subjects and single-source notices."""
    notices = []
    if patch_available is False:
        notices.append(FULL_INSTALL_NOTE)
    bullets = '\n'.join(f'- {subject}' for subject in subjects if subject)
    if notices and bullets:
        notes = '\n\n'.join(notices) + '\n\n' + bullets
    elif notices:
        notes = '\n\n'.join(notices)
    else:
        notes = bullets
    return {
        'notices': notices,
        'notes': notes,
        'full_install_note': FULL_INSTALL_NOTE,
    }


def write_sha256_checksum(target: Path, output: Path | None = None) -> dict:
    if not target.is_file():
        raise FileNotFoundError(f'Checksum target not found: {target}')
    dest = output if output is not None else target.with_name(target.name + '.sha256')
    digest = file_sha256(target).lower()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(f'{digest}  {target.name}\n'.encode('utf-8'))
    return {'file': str(target), 'output': str(dest), 'filename': target.name, 'sha256': digest}


def _parse_bool(value: str | bool, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    cleaned = value.strip().lower()
    if not cleaned:
        return default
    if cleaned in ('true', '1', 'yes'):
        return True
    if cleaned in ('false', '0', 'no'):
        return False
    raise ValueError(f'Invalid boolean value: {value}')


def ci_preflight(*, event_name: str, ref_type: str, ref_name: str, dry_run: str | bool = 'true',
                 input_version: str = '', skip_tests: str | bool = 'false',
                 repository: str = RELEASE_REPOSITORY, pyproject: Path = Path('pyproject.toml'),
                 base_ref: str = 'origin/main', repo: Path | None = None,
                 api=gh_api, run=subprocess.run) -> dict:
    """Validate GitHub Actions release inputs, tag/version match, main ancestry, and release absence."""
    validate_repository(repository)
    project_version = pyproject_version(pyproject)
    skip_tests_flag = _parse_bool(skip_tests, default=False)
    if event_name == 'push':
        mode = 'release'
        run_tests = True
    elif event_name == 'workflow_dispatch':
        is_dry_run = _parse_bool(dry_run, default=True)
        if is_dry_run:
            mode = 'dry-run'
            run_tests = not skip_tests_flag
        else:
            if ref_type != 'tag':
                raise ValueError('실제 릴리스는 vX.Y.Z 태그를 푸시하거나 태그 ref에서 실행해야 합니다. '
                                 '리허설은 dry_run=true를 사용하세요.')
            mode = 'release'
            run_tests = not skip_tests_flag
    else:
        raise ValueError(f'Unsupported release workflow event: {event_name}')

    if mode == 'release':
        if ref_type != 'tag' or not ref_name.startswith('v'):
            raise ValueError(f'실제 릴리스 태그는 vX.Y.Z 형식이어야 합니다: {ref_name}')
        version = ref_name[1:]
        version_tuple(version)
        if version != project_version:
            raise ValueError(f'태그 버전({version})이 pyproject.toml 버전({project_version})과 다릅니다.')
        ancestor = _git(['merge-base', '--is-ancestor', 'HEAD', base_ref], repo=repo, run=run)
        if ancestor.returncode != 0:
            raise ValueError(f'대상 커밋이 {base_ref}의 조상이 아닙니다. main에 머지된 커밋에만 태그를 붙이세요.')
        tag = f'v{version}'
        check_release_absent(repository, tag, api=api, include_drafts=False)
    else:
        version = input_version.strip() or project_version
        version_tuple(version)
        tag = f'v{version}'

    return {
        'mode': mode,
        'version': version,
        'tag': tag,
        'repository': repository,
        'run_tests': run_tests,
        'project_version': project_version,
    }


def plan_patch(directory: Path, previous: str | None, *, allow_missing: bool = False) -> dict:
    if previous is not None and not re.fullmatch('[0-9a-f]{64}', previous):
        raise ValueError('Invalid previous runtime fingerprint')
    if allow_missing and not directory.exists():
        if previous is None:
            return {'runtime_fingerprint': None, 'patch_available': False,
                    'reason': '신뢰할 이전 지문 없음: 패치 없음, 전체 설치만'}
        return {'runtime_fingerprint': None, 'patch_available': None,
                'reason': '새 번들 없음: 미정 (-DryRun -Build로 지문 확인)'}
    current = verify_bundle_fingerprint(directory)
    compatible = previous == current
    reason = ('이전 지문과 새 지문 일치' if compatible else
              '이전 지문 없음: 전체 설치 필요' if previous is None else '런타임 지문 변경: 전체 설치 필요')
    return {'runtime_fingerprint': current, 'patch_available': compatible, 'reason': reason}


def checked_signing_key(path: Path):
    from generate_update_key import load_signing_key
    from generate_update_manifest import validate_signing_key
    key = load_signing_key(path)
    validate_signing_key(key)
    return key


def _default_key_path() -> Path:
    from generate_update_key import default_key_path
    return default_key_path()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    previous = commands.add_parser('previous')
    previous.add_argument('--repository', required=True)
    previous.add_argument('--version', required=True)
    previous.add_argument('--allow-equal-version', action='store_true')
    previous.add_argument('--expected-tag', help='빌드 기준이 된 공개 버전 태그. 첫 릴리스면 빈 문자열')

    plan = commands.add_parser('plan')
    plan.add_argument('--directory', type=Path, required=True)
    plan.add_argument('--previous-fingerprint')
    plan.add_argument('--allow-missing', action='store_true')

    preflight = commands.add_parser('preflight')
    preflight.add_argument('--private-key', type=Path, default=None)

    key_info = commands.add_parser('key-info')
    key_info.add_argument('--private-key', type=Path, default=None)

    prepare_key = commands.add_parser('prepare-key')
    prepare_key.add_argument('--private-key', type=Path, required=True)

    sign = commands.add_parser('sign')
    sign.add_argument('--private-key', type=Path, default=None)
    sign.add_argument('--version', required=True)
    sign.add_argument('--runtime-fingerprint', type=Path, required=True)
    sign.add_argument('--previous-fingerprint')
    sign.add_argument('--full', type=Path, required=True)
    sign.add_argument('--patch', type=Path)
    sign.add_argument('--output', type=Path, required=True)

    checksum = commands.add_parser('checksum')
    checksum.add_argument('--file', type=Path, required=True)
    checksum.add_argument('--output', type=Path)

    notes = commands.add_parser('notes')
    notes.add_argument('--version', required=True)
    notes.add_argument('--ref', default='HEAD')
    notes.add_argument('--previous-tag', help='마지막으로 공개한 태그. 생략하면 가장 높은 이전 버전 태그')
    notes.add_argument('--extra-subject', action='append', default=[])
    notes.add_argument('--output', type=Path)
    notes.add_argument('--setup', type=Path, help='docs/releases의 글에 크기와 해시를 채울 전체 설치 파일')
    notes.add_argument('--patch', type=Path, help='함께 공개할 경량 패치')
    patch_group = notes.add_mutually_exclusive_group()
    patch_group.add_argument('--patch-available', action='store_true')
    patch_group.add_argument('--full-install-only', action='store_true')

    ci_check = commands.add_parser('ci-preflight')
    ci_check.add_argument('--event-name', required=True)
    ci_check.add_argument('--ref-type', required=True)
    ci_check.add_argument('--ref-name', required=True)
    ci_check.add_argument('--dry-run', default='true')
    ci_check.add_argument('--input-version', default='')
    ci_check.add_argument('--skip-tests', default='false')
    ci_check.add_argument('--repository', default=RELEASE_REPOSITORY)
    ci_check.add_argument('--pyproject', type=Path, default=Path('pyproject.toml'))
    ci_check.add_argument('--base-ref', default='origin/main')

    absent = commands.add_parser('check-release-absent')
    absent.add_argument('--repository', default=RELEASE_REPOSITORY)
    absent.add_argument('--tag', required=True)
    absent.add_argument('--include-drafts', action='store_true')

    py_check = commands.add_parser('check-python-version')
    py_check.add_argument('--python-version-file', type=Path, default=Path('.python-version'))
    py_check.add_argument('--allow-non-ci-build', action='store_true')

    junit_check = commands.add_parser('check-junit-no-skips')
    junit_check.add_argument('--junit', type=Path, required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == 'previous':
            if args.allow_equal_version:
                result = previous_release(args.repository, args.version, allow_equal=True)
            else:
                result = previous_release(args.repository, args.version)
            if args.expected_tag is not None and (result['tag'] or '') != args.expected_tag:
                raise ValueError(f"빌드 기준 버전({args.expected_tag or '없음'})과 현재 공개 버전"
                                 f"({result['tag'] or '없음'})이 다릅니다. 전체 작업을 다시 실행하세요.")
        elif args.command == 'plan':
            result = plan_patch(args.directory, args.previous_fingerprint, allow_missing=args.allow_missing)
        elif args.command == 'key-info':
            from generate_update_key import private_key_path
            key_path = args.private_key or _default_key_path()
            data = private_key_path(key_path).read_bytes()
            result = {'encrypted': b'-----BEGIN ENCRYPTED PRIVATE KEY-----' in data}
        elif args.command == 'prepare-key':
            from generate_update_key import KEY_PEM_ENV, materialize_signing_key
            raw_secret = os.environ.get(KEY_PEM_ENV, '')
            result = materialize_signing_key(args.private_key, raw_secret, require_encrypted=True)
        elif args.command == 'preflight':
            checked_signing_key(args.private_key or _default_key_path())
            result = {'signing_key': 'verified'}
        elif args.command == 'sign':
            from generate_update_manifest import build_manifest, write_signed_manifest
            key = checked_signing_key(args.private_key or _default_key_path())
            manifest = build_manifest(version=args.version, runtime=args.runtime_fingerprint, full=args.full,
                                      previous_fingerprint=args.previous_fingerprint, patch=args.patch)
            write_signed_manifest(manifest, key, args.output)
            result = asdict(manifest)
        elif args.command == 'checksum':
            result = write_sha256_checksum(args.file, args.output)
        elif args.command == 'notes':
            patch_state = (True if args.patch_available else
                           False if args.full_install_only else None)
            collected = collect_release_subjects(args.version, ref=args.ref, extra_subjects=args.extra_subject,
                                                 previous_tag=args.previous_tag)
            formatted = format_release_notes(collected['subjects'], patch_available=patch_state)
            written = release_notes.notes_path(args.version)
            # 글이 없으면(버전 PR 전의 드라이런, 비상 로컬 발행) 커밋 제목을 그대로 쓴다. 실제 릴리스는 check_release_notes가 먼저 막는다.
            if args.setup is not None and written.is_file() and collected['previous_tag']:
                formatted['notes'] = release_notes.render(
                    written.read_text(encoding='utf-8'), version=args.version, previous_tag=collected['previous_tag'],
                    version_subject=collected['version_subject'], notes_only=collected['notes_only'],
                    setup=args.setup, patch=args.patch)
            result = {**collected, **formatted}
            if args.output is not None:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_bytes(formatted['notes'].encode('utf-8'))
                result['output'] = str(args.output)
        elif args.command == 'ci-preflight':
            result = ci_preflight(
                event_name=args.event_name, ref_type=args.ref_type, ref_name=args.ref_name,
                dry_run=args.dry_run, input_version=args.input_version, skip_tests=args.skip_tests,
                repository=args.repository, pyproject=args.pyproject, base_ref=args.base_ref,
            )
            if result['mode'] == 'release':
                check_release_notes(args.repository, result['version'])
        elif args.command == 'check-python-version':
            result = check_python_version(args.python_version_file, allow_non_ci_build=args.allow_non_ci_build)
        elif args.command == 'check-junit-no-skips':
            result = check_junit_no_skips(args.junit)
        else:
            result = check_release_absent(args.repository, args.tag, include_drafts=args.include_drafts)
    except (OSError, ValueError, TypeError, KeyError, RecursionError, ET.ParseError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'Release metadata failed: {exc}\n')
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
