"""#493 앱 시작 단계별 시간: 시각을 단계로 바꾸는 규칙과, 실제 앱을 켜서 재는 스크립트가 끝까지 도는지 본다."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from my_video_manager.startup_timing import FIRST_LIST_MARK, describe, summarize

ROOT = Path(__file__).resolve().parents[1]


def test_summarize_counts_from_process_creation_and_orders_by_time():
    report = summarize({'process': 1000.0, 'python': 1180.0, 'imports': 1500.0, 'qt_app': 1600.0, 'core': 1650.0,
                        'window': 1900.0, 'web_document': 1850.0, 'shown': 1950.0, 'web_first_paint': 2100.0,
                        'loaded': 2200.0, 'first_list': 2250.0})
    assert report['origin'] == 'process'
    # 웹 문서는 주 창을 다 만들기 전에 읽기 시작하므로 시각 순서로 늘어놓는다.
    assert list(report['points']) == ['process', 'python', 'imports', 'qt_app', 'core', 'web_document', 'window',
                                      'shown', 'web_first_paint', 'loaded', 'first_list']
    assert report['points']['first_list'] == 1250.0
    assert report['stages'] == {'Qt 앱까지': 600.0, '코어 준비': 50.0, '웹 셸 로드': 550.0, '첫 목록 그리기': 50.0}


def test_list_already_painted_when_ready_arrives_keeps_both_times_without_negative_wait():
    report = summarize({'python': 1000.0, 'core': 1100.0, 'first_list': 1300.0, 'loaded': 1324.0})
    assert report['points']['first_list'] == 300.0
    assert report['points']['loaded'] == 324.0
    assert report['stages']['웹 셸 로드'] == 224.0
    assert report['stages']['첫 목록 그리기'] == 0.0


def test_summarize_falls_back_to_python_start_and_skips_missing_points():
    report = summarize({'process': None, 'python': 500.0, 'qt_app': 900.0, 'core': 1000.0, 'loaded': 1400.0})
    assert report['origin'] == 'python'
    assert report['points'] == {'python': 0.0, 'qt_app': 400.0, 'core': 500.0, 'loaded': 900.0}
    # 첫 목록 시각이 없으면 그 단계는 빼고, 로그 줄은 없다고 밝힌다.
    assert report['stages'] == {'Qt 앱까지': 400.0, '코어 준비': 100.0, '웹 셸 로드': 400.0}
    line = describe(report)
    assert line.startswith('시작 단계 시간: 첫 목록 시각 없음')
    assert json.loads(line[line.index('{'):]) == report


def test_web_mark_name_matches_frontend():
    source = (ROOT / 'frontend/src/lib/startup-timing.ts').read_text(encoding='utf-8')
    assert f'export const FIRST_LIST_MARK = "{FIRST_LIST_MARK}"' in source


def test_offscreen_measurement_reports_missing_ffprobe_before_launching_app(tmp_path):
    # PATH와 Windows의 winget 대체 경로를 함께 비워도 숨은 오류 창을 기다리지 않는다.
    env = {**os.environ, 'PATH': str(tmp_path), 'LOCALAPPDATA': str(tmp_path)}
    result = subprocess.run([sys.executable, str(ROOT / 'scripts/measure_startup.py'), '--offscreen',
                             '--videos', '3', '--runs', '1', '--root', str(tmp_path)],
                            env=env, capture_output=True, timeout=30)
    assert result.returncode == 2 and b'ffprobe' in result.stderr, result.stderr


@pytest.mark.skipif(sys.platform not in ('win32', 'linux'), reason='웹 셸 테스트는 Windows와 Linux에서 실행한다')
def test_measure_script_starts_real_app_and_reads_every_stage(tmp_path):
    out = tmp_path / 'startup.json'
    completed = subprocess.run([sys.executable, str(ROOT / 'scripts/measure_startup.py'), '--videos', '3', '--runs', '1',
                                '--offscreen', '--cover-trial', '--root', str(tmp_path), '--json', str(out)],
                               capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=280)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    print(completed.stdout)
    result = json.loads(out.read_text(encoding='utf-8'))['3']
    baseline, = result['baseline']
    points = baseline['points']
    order = ['python', 'imports', 'qt_app', 'core', 'window', 'shown', 'loaded']
    if sys.platform == 'win32':
        order.insert(0, 'process')  # 프로세스 생성 시각은 Windows에서만 읽는다.
    assert baseline['origin'] == order[0]
    assert [points[name] for name in order] == sorted(points[name] for name in order), points
    # 웹은 준비 메시지를 보낸 뒤 그린다. Python이 메시지를 받는 시각과 그림의 순서는 정해져 있지 않다.
    assert points['shown'] <= points['first_list'], points
    assert points['core'] < points['web_document'] < points['first_list'], points
    # 첫 칠하기 기록은 새 프로필의 첫 실행에서 빠질 수 있어 단계 경계로 쓰지 않는다.
    assert points.get('web_first_paint', points['first_list']) <= points['first_list'], points
    assert set(baseline['stages']) == {'Qt 앱까지', '코어 준비', '웹 셸 로드', '첫 목록 그리기'}
    assert baseline['stages']['첫 목록 그리기'] == round(max(0, points['first_list'] - points['loaded']), 1)
    trial, = result['cover_trial']
    # 앞 실행이 끌 때 저장한 지난 화면(#518)이 코어를 연 뒤, 주 창보다 먼저 그려진다.
    assert trial['points']['core'] < trial['points']['cover'] < trial['points']['window'], trial['points']
    assert trial['points']['cover'] < trial['points']['first_list'], trial['points']
    # 스크립트가 만든 합성 라이브러리는 끝나면 지운다.
    assert [path.name for path in tmp_path.iterdir()] == ['startup.json']
