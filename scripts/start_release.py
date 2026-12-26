"""release-start.yml용. pyproject.toml의 버전이 새 버전이면 지금 커밋에 태그를 만들고 release.yml을 실행한다.
docs/releases/vX.Y.Z.md에 릴리스 글이 없거나 빠진 것이 있으면 태그를 만들기 전에 멈춘다.

중간에 멈춘 실행을 다시 돌려도 된다. 이미 있는 태그와 Release를 보고 남은 일만 한다.
"""
import json
import subprocess
import sys

from release_metadata import (RELEASE_REPOSITORY, check_release_absent, check_release_notes, gh_api,
                              pyproject_version, version_tuple)


def gh_post(endpoint, payload):
    result = subprocess.run(['gh', 'api', '--method', 'POST', endpoint, '--hostname', 'github.com', '--input', '-'],
                            input=json.dumps(payload).encode(), capture_output=True, timeout=60)
    if result.returncode:
        raise ValueError(f'{endpoint} 요청 실패: {result.stderr.decode("utf-8", "replace").strip()}')
    return json.loads(result.stdout or b'null')


def git(*arguments):
    return subprocess.run(['git', *arguments], check=True, capture_output=True, text=True, encoding='utf-8').stdout.split()


def released_versions():
    for tag in git('tag', '--list', 'v[0-9]*'):
        try:
            yield version_tuple(tag[1:])
        except ValueError:
            pass


def start_release(version, *, repository=RELEASE_REPOSITORY, api=gh_api, post=gh_post):
    """한 일을 돌려준다. 새 버전이 아니면 아무것도 바꾸지 않는다."""
    tag, target = f'v{version}', version_tuple(version)
    head, = git('rev-parse', 'HEAD')
    versions = set(released_versions())
    if target in versions:
        tagged, = git('rev-parse', f'refs/tags/{tag}^{{commit}}')
        if tagged != head:
            return f'{tag}은 이미 다른 커밋에 있음. 새 버전이 아니므로 할 일이 없음'
        # 앞선 실행이 태그만 만들고 멈췄다. Release까지 있으면 여기서 오류로 끝난다.
        check_release_absent(repository, tag, api=api, include_drafts=True)
        done = f'{tag}은 이미 이 커밋에 있음'
    else:
        if versions and target < max(versions):
            raise ValueError(f'{version}은 이미 나온 {".".join(map(str, max(versions)))}보다 낮습니다.')
        check_release_notes(repository, version, api=api)
        created = post(f'repos/{repository}/git/tags',
                       {'tag': tag, 'message': f'버전 {version} 릴리스', 'object': head, 'type': 'commit'})
        post(f'repos/{repository}/git/refs', {'ref': f'refs/tags/{tag}', 'sha': created['sha']})
        done = f'{tag} 태그를 {head}에 만듦'
    post(f'repos/{repository}/actions/workflows/release.yml/dispatches', {'ref': tag, 'inputs': {'dry_run': 'false'}})
    return f'{done}. release.yml 실행을 요청함'


def main():
    try:
        print(start_release(pyproject_version()))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f'릴리스를 시작하지 못함: {error}')


if __name__ == '__main__':
    main()
