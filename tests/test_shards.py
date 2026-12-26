"""CI 조각을 모두 합치면 전체 테스트가 정확히 한 번씩 돈다."""
import pytest

import shards


def owners(weights, count, tests):
    """파일마다 tests개의 테스트를 맡은 조각 번호 목록."""
    plan = shards.plan(weights, count)
    return {name: [[shard for shard in range(1, count + 1)
                    if shard in plan[name] and plan[name][position % len(plan[name])] == shard]
                   for position in range(tests)] for name in weights}


@pytest.mark.parametrize('count', [1, 2, 7, 20, 300])
@pytest.mark.parametrize('weights', [
    {'test_a.py': 0.0},
    {'test_a.py': 500.0, 'test_b.py': 1.0, 'test_c.py': 1.0},
    {f'test_{number}.py': float(number % 13) for number in range(180)},
], ids=['하나', '한 파일이 대부분', '고르게 많음'])
def test_every_test_runs_in_exactly_one_shard(weights, count):
    for name, shards_of_tests in owners(weights, count, 50).items():
        assert all(len(shard) == 1 for shard in shards_of_tests), name


def test_one_slow_file_is_shared_so_that_shards_finish_together():
    weights = {'test_slow.py': 300.0, **{f'test_{number}.py': 10.0 for number in range(30)}}
    loads = [0.0] * 10
    for name, assigned in shards.plan(weights, 10).items():
        for shard in assigned:
            loads[shard - 1] += weights[name] / len(assigned)
    assert max(loads) < 1.25 * sum(loads) / 10


def test_file_without_a_recorded_time_still_gets_a_shard():
    assert shards.file_weights(['test_never_measured.py'])['test_never_measured.py'] > 0


@pytest.mark.parametrize('text', ['0/3', '4/3'])
def test_shard_outside_the_range_is_rejected(text):
    with pytest.raises(ValueError, match='MVM_TEST_SHARD'):
        shards.Shard(text)
