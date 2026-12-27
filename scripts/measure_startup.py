"""앱을 켤 때 단계마다 걸린 시간을 잰다(#493).

합성 라이브러리(영상 수 지정, 가짜 미디어와 작은 PNG 썸네일)를 만들고 실제 앱(`main`)을 자식 프로세스로 여러 번
켜서 프로세스 생성부터 첫 목록 그림까지의 시각을 모은다(`my_video_manager.startup_timing`). 합성 파일은 실제
영상이 아니므로 시작 검사·업데이트 확인과 백그라운드 해상도·썸네일 채우기는 끄고, 첫 목록을 그리면 바로 끈다.
첫 실행은 디스크 캐시가 찬 뒤의 실행보다 느리므로 따로 보여 준다.

--cover-trial은 지난 화면 먼저 보이기(#518, `my_video_manager.last_screen`)를 켠 실행과 끈 실행을 번갈아 잰다.
끈 실행은 저장한 그림과 창 위치를 지우고 켜며, 앱은 끌 때 그림을 다시 저장하므로 다음 켠 실행이 그 그림을 쓴다.

    .venv/Scripts/python.exe scripts/measure_startup.py
    .venv/Scripts/python.exe scripts/measure_startup.py --videos 20,5000 --runs 7 --cover-trial
    .venv/Scripts/python.exe scripts/measure_startup.py --offscreen --json startup.json

설치판은 이 스크립트 없이 `%USERPROFILE%/.my-video-manager/logs/app.log`의 "시작 단계 시간" 줄로 읽는다.
"""

import sys

CHILD_FLAG = '--child'


def run_child(arguments):
    """자식 프로세스: 실제 앱 main()을 켜고 첫 목록 뒤 결과를 JSON으로 남기고 끈다."""
    import json
    from pathlib import Path
    from my_video_manager import startup_timing
    from my_video_manager import __main__ as entry

    data, out = Path(arguments[0]), Path(arguments[1])
    original_mark = startup_timing.mark
    state = {'window': None}

    def mark(name):
        original_mark(name)
        if name == 'imports':
            patch_window()
        elif name == 'qt_app':
            start_watch()

    def patch_window():
        from my_video_manager.resolution_controls import ResolutionControls
        from my_video_manager.ui import MainWindow
        MainWindow.scan_on_startup = lambda self: None
        ResolutionControls.tick = lambda self: None
        init = MainWindow.__init__

        def wrapped(self, *args, **kwargs):
            init(self, *args, **kwargs)
            state['window'] = self
        MainWindow.__init__ = wrapped

    def start_watch():
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance()
        timer = QTimer(app)
        timer.setInterval(20)
        deadline = startup_timing.epoch_ms() + 120_000

        def check():
            if startup_timing.last_report is None:
                if startup_timing.epoch_ms() > deadline:
                    timer.stop()
                    out.write_text(json.dumps({'error': '첫 목록을 2분 안에 그리지 못했습니다.'}), encoding='utf-8')
                    app.exit(3)
                return
            # 첫 목록 알림은 그 목록이 화면에 그려지기 전에 올 수 있다. 그때 끄면 지난 화면(last_screen)에 찍을 그림이 없어
            # 다음 "지난 화면 먼저" 실행이 덮개 없이 뜬다. 그려진 그림이 생길 때까지(길어야 5초) 기다렸다가 끈다.
            # 재는 값은 last_report에 이미 굳어 있어 기다려도 바뀌지 않는다.
            frame_deadline = state.setdefault('frame_deadline', startup_timing.epoch_ms() + 5_000)
            if startup_timing.epoch_ms() < frame_deadline and state['window'].web_host.current_frame() is None:
                return
            timer.stop()
            out.write_text(json.dumps(startup_timing.last_report, ensure_ascii=False), encoding='utf-8')
            # 완전 종료는 라이브러리 화면을 다음 시작용 그림으로 저장한다(last_screen).
            state['window'].tray.quit()

        timer.timeout.connect(check)
        timer.start()

    startup_timing.mark = mark
    sys.argv = ['my-video-manager', '--data-dir', str(data)]
    return entry.main()


if __name__ == '__main__' and sys.argv[1:2] == [CHILD_FLAG]:
    raise SystemExit(run_child(sys.argv[2:]))


import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
from statistics import median
import struct
import subprocess
import tempfile
import zlib

from my_video_manager import last_screen
from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.startup_timing import POINTS, STAGES


def png_bytes(width=640, height=360):
    """썸네일 대신 쓸 가로 그러데이션 PNG(카드 그리기에 실제 이미지 디코딩이 들게 한다)."""
    row = bytes([0]) + bytes(channel for x in range(width) for channel in (x * 255 // width, 90, 160))
    raw = row * height

    def chunk(kind, body):
        return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body))
    header = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b'')


class FakeMedia:
    def __init__(self):
        self.thumbnail = png_bytes()

    def read(self, path):
        return MediaInfo(1500, 'matroska')

    def capture(self, path, destination, seconds):
        destination.write_bytes(self.thumbnail)


def build_library(root: Path, count: int) -> Path:
    watched = root / 'watched'
    for index in range(count):
        path = watched / f'series{index % 50:02d}' / f'Show {index % 50:02d} - {index:05d}.mkv'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f'video-{index}'.encode() * 50)
    watched.mkdir(exist_ok=True)
    data = root / 'data'
    core = AppCore(media=FakeMedia(), clock=lambda: datetime.now(timezone.utc), database=data / 'library.sqlite3')
    try:
        core.set_minimum_duration(0)
        core.add_watched_folder(watched)
        core.scan()
    finally:
        core.close()
    return data


def launch(data: Path, *, offscreen: bool, cover: bool = False) -> dict:
    out = data.parent / 'result.json'
    out.unlink(missing_ok=True)
    if not cover:
        for name in (last_screen.PICTURE, last_screen.STATE):
            (data / name).unlink(missing_ok=True)
    command = [sys.executable, str(Path(__file__).resolve()), CHILD_FLAG, str(data), str(out)]
    environment = dict(os.environ)
    if offscreen:
        environment['QT_QPA_PLATFORM'] = 'offscreen'
    completed = subprocess.run(command, env=environment, capture_output=True, text=True, encoding='utf-8',
                               errors='replace', timeout=180)
    if not out.is_file():
        raise RuntimeError(f'앱이 결과 없이 끝났습니다(종료 코드 {completed.returncode}).\n{completed.stderr[-4000:]}')
    report = json.loads(out.read_text(encoding='utf-8'))
    if 'error' in report:
        raise RuntimeError(report['error'] + '\n' + completed.stderr[-4000:])
    return report


def print_runs(title: str, runs: list[dict]) -> None:
    names = [name for name in POINTS if any(name in run['points'] for run in runs)]
    print(f'\n{title}: {len(runs)}회, 시작점 {runs[0]["origin"]} 기준 ms (첫 실행 | 나머지 중앙값 | 나머지 범위)')

    def row(label, values):
        first, rest = values[0], [value for value in values[1:] if value is not None]
        middle = f'{median(rest):>8.0f}' if rest else f'{"-":>8}'
        spread = f'{min(rest):>6.0f}~{max(rest):<6.0f}' if rest else ''
        print(f'  {label:<34}{"-" if first is None else f"{first:.0f}":>8} |{middle} | {spread}')
    for name in names:
        row(POINTS[name], [run['points'].get(name) for run in runs])
    print('  단계')
    for label, _, _ in STAGES:
        row('  ' + label, [run['stages'].get(label) for run in runs])


def main() -> None:
    sys.stdout.reconfigure(errors='backslashreplace')
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--videos', default='20,5000', help='쉼표로 나눈 라이브러리 크기(기본 20,5000)')
    parser.add_argument('--runs', type=int, default=5, help='크기마다 켤 횟수(기본 5)')
    parser.add_argument('--offscreen', action='store_true', help='실제 창 대신 offscreen으로 켠다(CI)')
    parser.add_argument('--cover-trial', action='store_true', help='지난 화면 먼저 보이기를 켠 실행도 번갈아 잰다')
    parser.add_argument('--root', type=Path, help='합성 라이브러리를 만들 폴더(기본: 임시 폴더). 끝나면 지운다.')
    parser.add_argument('--json', type=Path, help='모든 실행 결과를 JSON으로 남길 파일')
    arguments = parser.parse_args()
    counts = [int(value) for value in arguments.videos.split(',')]
    if arguments.runs < 1 or any(count < 0 for count in counts):
        parser.error('--runs는 1 이상, --videos는 0 이상이어야 합니다.')
    if arguments.offscreen:
        # 실제 앱은 시작할 때 두 실행 파일을 찾는다. 화면 없는 검사에서 오류 창을 닫아 줄 사람이 없다.
        from my_video_manager.adapters import FFmpegMediaReader
        try:
            FFmpegMediaReader()
        except RuntimeError as error:
            parser.error(str(error))
    results = {}
    for count in counts:
        root = Path(tempfile.mkdtemp(prefix='mvm-startup-', dir=arguments.root))
        try:
            data = build_library(root, count)
            baseline, trial = [], []
            for _ in range(arguments.runs):
                baseline.append(launch(data, offscreen=arguments.offscreen))
                if arguments.cover_trial:
                    trial.append(launch(data, offscreen=arguments.offscreen, cover=True))
            results[str(count)] = {'baseline': baseline, 'cover_trial': trial}
            print_runs(f'영상 {count}개, 지난 화면 없이', baseline)
            if trial:
                print_runs(f'영상 {count}개, 지난 화면 먼저', trial)
                missing = sum('cover' not in run['points'] for run in trial)
                if missing:
                    print(f'  지난 화면이 보이지 않은 실행 {missing}회(끌 때 그림을 찍지 못했거나 화면이 맞지 않음)')
        finally:
            shutil.rmtree(root, ignore_errors=True)
    if arguments.json:
        arguments.json.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding='utf-8')


if __name__ == '__main__':
    main()
