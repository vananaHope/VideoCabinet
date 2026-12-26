"""CI 조각(MVM_TEST_SHARD=i/n)이 맡을 테스트 파일을 정한다.

파일 단위로 나눠 조각마다 자기 파일만 import한다. shard_weights.json의 걸린 시간은 고르게 나누는 데만 쓴다.
기록이 없거나 오래돼도 모든 파일은 어느 한 조각에 들어가므로 빠지는 테스트는 없다.
"""
import json
import math
from pathlib import Path
from statistics import median

TESTS = Path(__file__).parent
WEIGHTS = TESTS / 'shard_weights.json'
IMPORT_SECONDS = 1.0


def plan(weights, count):
    """파일 이름 → 그 파일을 나눠 맡는 조각 번호(1부터) 목록. 목록이 여럿이면 테스트를 순서대로 돌아가며 맡는다."""
    limit = max(sum(weights.values()) / count / 2, IMPORT_SECONDS)
    pieces = []
    for name, seconds in weights.items():
        parts = min(count, max(1, math.ceil(seconds / limit)))
        pieces += [(seconds / parts + IMPORT_SECONDS, name)] * parts
    loads = [0.0] * count
    assigned = {name: [] for name in weights}
    for seconds, name in sorted(pieces, key=lambda piece: (-piece[0], piece[1])):
        lightest = min((shard for shard in range(count) if shard + 1 not in assigned[name]), key=loads.__getitem__)
        loads[lightest] += seconds
        assigned[name].append(lightest + 1)
    return assigned


def file_weights(names):
    recorded = json.loads(WEIGHTS.read_text(encoding='utf-8'))
    unknown = median(recorded.values())
    return {name: recorded.get(name, unknown) for name in names}


class Shard:
    def __init__(self, text):
        self.index, count = (int(part) for part in text.split('/'))
        if not 1 <= self.index <= count:
            raise ValueError(f'MVM_TEST_SHARD는 1/n~n/n 이어야 합니다: {text}')
        self.files = plan(file_weights(sorted(path.name for path in TESTS.glob('test_*.py'))), count)

    def skips_file(self, name):
        return name in self.files and self.index not in self.files[name]

    def keeps(self, name, position):
        """name 파일에서 nodeid 순서로 position번째인 테스트를 이 조각이 맡는지."""
        shards = self.files[name]
        return shards[position % len(shards)] == self.index
