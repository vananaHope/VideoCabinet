"""CI 조각을 나누는 기준(tests/shard_weights.json)을 pytest JUnit 결과에서 다시 만든다.

Windows tests 실행의 pytest-results-* 아티팩트를 내려받아 넘긴다.
    gh run download <실행 번호> --dir dist/junit
    python scripts/update_shard_weights.py dist/junit
"""
from collections import Counter
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ElementTree

WEIGHTS = Path(__file__).resolve().parents[1] / 'tests/shard_weights.json'


def measured(directory):
    seconds = Counter()
    for path in sorted(Path(directory).rglob('*.xml')):
        for case in ElementTree.parse(path).iter('testcase'):
            module = next(part for part in case.get('classname').split('.') if part.startswith('test_'))
            seconds[f'{module}.py'] += float(case.get('time'))
    return {name: round(value, 1) for name, value in sorted(seconds.items())}


def main():
    new = measured(sys.argv[1])
    if not new:
        raise SystemExit('JUnit 결과(*.xml)를 찾지 못했습니다.')
    # 조각에서 돌지 않는 frontend_tools 전용 파일은 결과에 없으므로 이전 기록을 남긴다.
    old = json.loads(WEIGHTS.read_text(encoding='utf-8'))
    weights = {name: value for name, value in sorted({**old, **new}.items()) if (WEIGHTS.parent / name).is_file()}
    WEIGHTS.write_text(json.dumps(weights, indent=0) + '\n', encoding='utf-8', newline='\n')
    print(f'{len(weights)}개 파일, 모두 {sum(weights.values()):.0f}초')


if __name__ == '__main__':
    main()
