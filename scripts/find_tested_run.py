"""main-tests.yml용. 지금 트리와 똑같은 트리로 통과한 PR의 Windows tests 실행을 찾아 `run=<URL>`을 출력한다.

못 찾거나 확실하지 않으면 `run=`만 출력해 전체 테스트가 돌게 한다. 이유는 stderr에 남긴다.
"""
import json
import os
import subprocess
import sys
from urllib.parse import urlencode


def github(path, **query):
    result = subprocess.run(['gh', 'api', f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}?{urlencode(query)}"],
                            check=True, capture_output=True, text=True, encoding='utf-8')
    return json.loads(result.stdout)


def tested_run(tree, cache_key, repository, api=github):
    # PR에서 만든 캐시는 다른 PR이 쓰지 못한다. main에 캐시가 없으면 main에서 한 번 돌려 다시 만든다.
    caches = api('actions/caches', key=cache_key, ref='refs/heads/main')['actions_caches']
    if not any(cache['key'] == cache_key for cache in caches):
        return None, 'main에 준비 도구 캐시가 없음'
    for artifact in api('actions/artifacts', name=f'pytest-results-{tree}-1', per_page=20)['artifacts']:
        run = api(f"actions/runs/{artifact['workflow_run']['id']}")
        # 포크의 PR은 결과 이름을 마음대로 지을 수 있으므로 이 저장소 브랜치의 실행만 믿는다.
        if (run['conclusion'] == 'success' and run['event'] == 'pull_request'
                and run['path'] == '.github/workflows/windows-tests.yml'
                and (run['head_repository'] or {}).get('full_name') == repository):
            return run['html_url'], '같은 트리가 PR에서 통과함'
    return None, '같은 트리로 통과한 PR 실행이 없음'


def main():
    tree = subprocess.run(['git', 'rev-parse', 'HEAD^{tree}'], check=True, capture_output=True, text=True).stdout.strip()
    try:
        run, reason = tested_run(tree, os.environ['CACHE_KEY'], os.environ['GITHUB_REPOSITORY'])
    except (subprocess.CalledProcessError, KeyError, TypeError, ValueError) as error:
        run, reason = None, f'조회 실패: {getattr(error, "stderr", None) or error!r}'
    print(f'tree {tree}: {reason} {run or ""}', file=sys.stderr)
    print(f'run={run or ""}')


if __name__ == '__main__':
    main()
