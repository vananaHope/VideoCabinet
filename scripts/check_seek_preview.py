"""진행 막대 미리보기 검사.

python scripts/check_seek_preview.py --offscreen
(Linux 클라우드) python scripts/linux_offscreen_check.py scripts/check_seek_preview.py --offscreen

--offscreen은 ffmpeg로 만든 가로 영상과 회전 정보가 있는 세로 영상을 실제 ffmpeg 어댑터로 등록하고, 가짜 플레이어로
1100×720 재생 화면을 띄운다. 미리보기 장면이 준비되면 진행 막대 가운데·왼쪽 끝·오른쪽 끝(가로 영상)과 가운데(세로 영상)에
마우스를 올려 팝업이 막대 바로 위, 창 안에 그림과 시각을 함께 그리는지 확인하고 창 이미지 위에 팝업을 겹친 캡처를 남긴다.
세로 영상은 손상된 저장분에서 시작한다. 데이터는 임시 폴더에 만들고 지운다.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import zipfile

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument('--offscreen', action='store_true', required=True)
parser.add_argument('--output', type=Path, default=Path('.local/seek-preview'))
args = parser.parse_args()
os.environ['QT_QPA_PLATFORM'] = 'offscreen'

from PySide6.QtCore import QEventLoop, QPoint, QRect, QTimer
from PySide6.QtGui import QFontDatabase, QPainter
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from my_video_manager.adapters import FFmpegMediaReader, executable
from my_video_manager.core import AppCore
from my_video_manager.seek_preview import PreviewCache
from my_video_manager.time_display import clock
from my_video_manager.ui import MainWindow
from my_video_manager.web_thumbnail import register_thumbnail_scheme


class Player:
    def __init__(self, surface):
        pass

    def play(self, path, start, *, subtitle):
        pass

    def close(self):
        pass

    def take_positions(self):
        return ()

    def take_eof(self):
        return False

    def playback_options(self):
        return (1, True)

    def apply_playback_options(self, options):
        pass

    def seek_to(self, position, *, resume=False):
        pass

    def set_subtitle(self, path):
        pass

    def execute(self, command):
        pass


def settle(ms=150):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def wait(predicate, label, seconds=60):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f'대기 시간 초과: {label}')
        settle(50)


def make_video(path, *, rotation=None):
    ffmpeg = executable('ffmpeg')
    source = path.with_suffix('.source.mp4')
    subprocess.run([ffmpeg, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=10:duration=60',
                    '-g', '10', '-pix_fmt', 'yuv420p', str(source)], check=True)
    rotate = ['-display_rotation', str(rotation)] if rotation is not None else []
    subprocess.run([ffmpeg, '-v', 'error', '-y', *rotate, '-i', str(source), '-c', 'copy', str(path)], check=True)
    source.unlink()


def main():
    app = QApplication([])
    register_thumbnail_scheme()
    if windir := os.environ.get('WINDIR'):
        for name in ('malgun.ttf', 'malgunbd.ttf', 'segoeui.ttf'):
            QFontDatabase.addApplicationFont(str(Path(windir) / 'Fonts' / name))
    args.output.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='mvm-seek-preview-'))
    result = {'passed': [], 'images': []}
    window = None
    try:
        videos = directory / 'videos'
        videos.mkdir()
        make_video(videos / '가로 영상.mp4')
        make_video(videos / '세로 영상.mp4', rotation=90)
        core = AppCore(media=FFmpegMediaReader(), clock=lambda: datetime.now(timezone.utc),
                       database=directory / 'data/library.sqlite3')
        for name in ('가로 영상.mp4', '세로 영상.mp4'):
            core.add_file(videos / name)
        by_title = {video.title: video for video in core.videos()}
        window = MainWindow(core, player_factory=Player)
        window.resize(1100, 720)
        window.show()
        progress = window.progress

        def shoot(video, seconds, name):
            window.play(video.id)
            window.sync_position()
            wait(lambda: core.seek_preview(video.id, video.duration) is not None, f'{name} 장면 준비')
            settle()
            x = round(5 + (progress.width() - 10) * seconds / progress.duration)
            QTest.mouseMove(progress, QPoint(x, 7))
            settle()
            popup = progress.preview
            assert popup.isVisible() and popup.image is not None, name
            assert popup.text == clock(seconds), (name, popup.text)
            rect = QRect(popup.mapToGlobal(QPoint(0, 0)), popup.size())
            bar = QRect(progress.mapToGlobal(QPoint(0, 0)), progress.size())
            bounds = QRect(window.mapToGlobal(QPoint(0, 0)), window.size())
            assert rect.bottom() < bar.top() and bounds.left() <= rect.left() and rect.right() <= bounds.right(), \
                (name, rect, bar, bounds)
            shot = window.grab()
            painter = QPainter(shot)
            painter.drawPixmap(window.mapFromGlobal(popup.pos()), popup.grab())
            painter.end()
            image = args.output / f'seek-preview-{name}.png'
            assert shot.save(str(image))
            result['passed'].append(name)
            result['images'].append(str(image))
            result[name] = {'popup': [popup.width(), popup.height()],
                            'image': [popup.image.width(), popup.image.height()]}

        landscape, portrait = by_title['가로 영상'], by_title['세로 영상']
        shoot(landscape, 30, 'middle')
        shoot(landscape, 0, 'left-end')
        shoot(landscape, landscape.duration, 'right-end')
        cache = PreviewCache(core.database.parent / 'previews')
        cache.directory.mkdir(exist_ok=True)
        with zipfile.ZipFile(cache.path(portrait.fingerprint), 'w') as archive:
            archive.writestr('manifest.json', '[]')
        shoot(portrait, 30, 'portrait')
        assert result['portrait']['image'][0] < result['portrait']['image'][1], result['portrait']
        assert result['middle']['image'][0] > result['middle']['image'][1], result['middle']
        window.end_playback()
    finally:
        if window is not None:
            window.tray.quitting = True
            window.close()
        app.processEvents()
        shutil.rmtree(directory, ignore_errors=True)
    print(json.dumps(result, ensure_ascii=False, indent=2))


main()
