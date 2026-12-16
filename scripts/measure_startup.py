"""앱을 켤 때 단계마다 걸린 시간을 잰다(#493).

합성 라이브러리(영상 수 지정, 가짜 미디어와 작은 PNG 썸네일)를 만들고 실제 앱(`main`)을 자식 프로세스로 여러 번
켜서 프로세스 생성부터 첫 목록 그림까지의 시각을 모은다(`my_video_manager.startup_timing`). 합성 파일은 실제
영상이 아니므로 시작 검사·업데이트 확인과 백그라운드 해상도·썸네일 채우기는 끄고, 첫 목록을 그리면 바로 끈다.
첫 실행은 디스크 캐시가 찬 뒤의 실행보다 느리므로 따로 보여 준다.

--cover-trial은 이슈의 두 번째 실험이다. 첫 실행이 끝날 때 찍은 웹 화면 그림을 다음 실행에서 네이티브 위젯으로
먼저 보여 주고(Qt 앱 직후의 별도 창, 주 창의 웹 셸 위 덮개) 그 그림이 처음 그려진 시각을 함께 잰다. 기능이 아니라
시험이므로 이 스크립트 안에서만 끼워 넣는다.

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
    options = dict(zip(arguments[2::2], arguments[3::2]))
    grab = Path(options['--grab']) if '--grab' in options else None
    cover = Path(options['--cover']) if '--cover' in options else None
    original_mark = startup_timing.mark
    state = {'window': None, 'covers': []}

    def mark(name):
        original_mark(name)
        if name == 'imports':
            patch_window()
        elif name == 'qt_app':
            start_watch()
            if cover:
                show_cover_window()

    def patch_window():
        from my_video_manager.resolution_controls import ResolutionControls
        from my_video_manager.ui import MainWindow
        MainWindow.scan_on_startup = lambda self: None
        ResolutionControls.tick = lambda self: None
        init = MainWindow.__init__

        def wrapped(self, *args, **kwargs):
            init(self, *args, **kwargs)
            state['window'] = self
            if cover:
                cover_web_shell(self)
        MainWindow.__init__ = wrapped

    def cover_label(name, parent=None):
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QPixmap
        from PySide6.QtWidgets import QLabel

        class Cover(QLabel):
            def paintEvent(self, event):
                super().paintEvent(event)
                original_mark(name)

        label = Cover(parent)
        label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        label.setPixmap(QPixmap(str(cover)))
        state['covers'].append(label)
        return label

    def show_cover_window():
        # 코어와 주 창보다 먼저 띄울 수 있는 가장 이른 자리: Qt 앱을 만든 직후.
        # 이벤트 루프는 주 창을 띄운 뒤에야 돌므로, 띄운 창을 한 번 그리게 이벤트를 처리한다.
        from PySide6.QtWidgets import QApplication
        label = cover_label('cover_window')
        label.resize(label.pixmap().size())
        label.show()
        QApplication.processEvents()

    def cover_web_shell(window):
        # 주 창이 보일 때부터 첫 목록까지 웹 셸 자리를 지난 화면으로 덮는다.
        from PySide6.QtCore import QEvent, QObject
        host = window.web_host
        label = cover_label('cover_overlay', host)

        class Follow(QObject):
            def eventFilter(self, watched, event):
                if event.type() == QEvent.Type.Resize:
                    label.setGeometry(host.rect())
                return False

        follow = Follow(label)
        host.installEventFilter(follow)
        label.setGeometry(host.rect())
        label.raise_()
        label.show()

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
            timer.stop()
            for label in state['covers']:
                label.hide()
            if grab:
                # 썸네일이 들어올 틈을 둔 뒤 웹 셸 자리를 찍는다(닫을 때 찍어 둔 그림 대신).
                QTimer.singleShot(1500, app, finish)
            else:
                finish()

        def finish():
            window = state['window']
            if grab:
                window.web_host.grab().save(str(grab))
            out.write_text(json.dumps(startup_timing.last_report, ensure_ascii=False), encoding='utf-8')
            window.tray.quit()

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


def launch(data: Path, *, offscreen: bool, grab: Path | None = None, cover: Path | None = None) -> dict:
    out = data.parent / 'result.json'
    out.unlink(missing_ok=True)
    command = [sys.executable, str(Path(__file__).resolve()), CHILD_FLAG, str(data), str(out)]
    if grab:
        command += ['--grab', str(grab)]
    if cover:
        command += ['--cover', str(cover)]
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
    names = [name for name in (*POINTS, 'cover_window', 'cover_overlay') if any(name in run['points'] for run in runs)]
    labels = {**POINTS, 'cover_window': '지난 화면 그림(별도 창)', 'cover_overlay': '지난 화면 그림(주 창 덮개)'}
    print(f'\n{title}: {len(runs)}회, 시작점 {runs[0]["origin"]} 기준 ms (첫 실행 | 나머지 중앙값 | 나머지 범위)')

    def row(label, values):
        first, rest = values[0], [value for value in values[1:] if value is not None]
        middle = f'{median(rest):>8.0f}' if rest else f'{"-":>8}'
        spread = f'{min(rest):>6.0f}~{max(rest):<6.0f}' if rest else ''
        print(f'  {label:<34}{"-" if first is None else f"{first:.0f}":>8} |{middle} | {spread}')
    for name in names:
        row(labels[name], [run['points'].get(name) for run in runs])
    print('  단계')
    for label, _, _ in STAGES:
        row('  ' + label, [run['stages'].get(label) for run in runs])


def main() -> None:
    sys.stdout.reconfigure(errors='backslashreplace')
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--videos', default='20,5000', help='쉼표로 나눈 라이브러리 크기(기본 20,5000)')
    parser.add_argument('--runs', type=int, default=5, help='크기마다 켤 횟수(기본 5)')
    parser.add_argument('--offscreen', action='store_true', help='실제 창 대신 offscreen으로 켠다(CI)')
    parser.add_argument('--cover-trial', action='store_true', help='지난 화면 그림을 먼저 보여 주는 시험도 번갈아 잰다')
    parser.add_argument('--root', type=Path, help='합성 라이브러리를 만들 폴더(기본: 임시 폴더). 끝나면 지운다.')
    parser.add_argument('--json', type=Path, help='모든 실행 결과를 JSON으로 남길 파일')
    arguments = parser.parse_args()
    counts = [int(value) for value in arguments.videos.split(',')]
    if arguments.runs < 1 or any(count < 0 for count in counts):
        parser.error('--runs는 1 이상, --videos는 0 이상이어야 합니다.')
    results = {}
    for count in counts:
        root = Path(tempfile.mkdtemp(prefix='mvm-startup-', dir=arguments.root))
        try:
            data = build_library(root, count)
            picture = root / 'last-screen.png' if arguments.cover_trial else None
            baseline, trial = [], []
            for index in range(arguments.runs):
                baseline.append(launch(data, offscreen=arguments.offscreen, grab=picture if index == 0 else None))
                if picture:
                    trial.append(launch(data, offscreen=arguments.offscreen, cover=picture))
            results[str(count)] = {'baseline': baseline, 'cover_trial': trial}
            print_runs(f'영상 {count}개', baseline)
            if trial:
                print_runs(f'영상 {count}개, 지난 화면 먼저(시험)', trial)
        finally:
            shutil.rmtree(root, ignore_errors=True)
    if arguments.json:
        arguments.json.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding='utf-8')


if __name__ == '__main__':
    main()
