"""설치판 로그와 Windows 설치 검사에서 같은 재생 시작 시간 기준을 쓴다."""
import json
from pathlib import Path

import pytest

from my_video_manager.app_logging import file_log_handler


@pytest.fixture
def measurement(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    import measure_playback

    return measure_playback


def test_summary_uses_median_nearest_rank_and_strict_150ms_threshold(measurement):
    times = [200, 100, 150, 300]
    assert measurement.summary(times) == {
        'count': 4, 'min_ms': 100, 'median_ms': 175, 'p95_ms': 300, 'max_ms': 300, 'over_150_ms': 2,
    }
    assert measurement.summary(range(20, 0, -1))['p95_ms'] == 19


def test_summary_of_the_latest_starts_contains_no_log_content(measurement, tmp_path, capsys):
    import logging

    path = tmp_path / 'app.log'
    handler = file_log_handler(path)
    try:
        for elapsed in (2000, 100, 151):
            handler.handle(logging.LogRecord('my_video_manager.playback_timing', logging.INFO, '', 0,
                                             '재생 시작 시간: %.0fms', (elapsed,), None))
        handler.handle(logging.LogRecord('other', logging.INFO, '', 0, '개인 폴더의 영상 제목', (), None))
    finally:
        handler.close()
    before = path.read_bytes()
    measurement.main([str(path), '--last', '2'])
    assert json.loads(capsys.readouterr().out) == {
        'count': 2, 'min_ms': 100, 'median_ms': 125.5, 'p95_ms': 151, 'max_ms': 151, 'over_150_ms': 1,
    }
    assert path.read_bytes() == before


@pytest.mark.parametrize('text, count', [
    ('무관한 로그', '1'),
    ('INFO 재생 시작 시간: 별도 비공개 정보', '1'),
    ('INFO 재생 시작 시간: 10ms', '2'),
    ('INFO 재생 시작 시간: 10ms', '0'),
])
def test_missing_or_invalid_data_cannot_look_like_fast_playback(measurement, tmp_path, capsys, text, count):
    log = tmp_path / 'app.log'
    log.write_text(text, encoding='utf-8')
    with pytest.raises(SystemExit) as result:
        measurement.main([str(log), '--last', count])
    assert result.value.code == 2
    captured = capsys.readouterr()
    assert not captured.out and text not in captured.err


def test_preload_summary_excludes_warmups_and_adds_costs_of_the_same_trial(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'scripts'))
    import compare_preload

    direct = iter([(0, 999), (0, 111), (0, 123), (0, 144)])
    prepared = iter([(999, 999), (200, 5), (50, 10), (100, 20)])
    monkeypatch.setattr(compare_preload, 'trial', lambda window, path, preload: next(prepared if preload else direct))
    stats = compare_preload.compare(None, None, 3)
    assert stats['direct']['max_ms'] == 144
    assert stats['prepared']['median_ms'] == 10
    assert stats['preparation']['median_ms'] == 100
    assert stats['total_with_preparation']['median_ms'] == 120
