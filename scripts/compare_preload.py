"""합성 영상의 이어 볼 장면이 실제로 보일 때까지 걸린 시간을 비교한다(#492).

일반 재생과 숨긴 창에 미리 열었다가 재생하는 경우를 번갈아 잰다.
별도 Qt 창과 mpv를 쓰며 앱, 사용자 영상, 시청 기록에 접근하지 않는다.
"""
import argparse
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter

from measure_playback import summary
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from my_video_manager.adapters import HWDEC, _prepare_mpv_runtime, executable


def make_video(path):
    # 잘못된 위치에서 시작하거나 직전 영상이 남은 경우를 잡기 위해 3초부터만 중앙을 초록색으로 칠한다.
    marker = ("drawbox=x=490:y=250:w=300:h=220:color=red:t=fill,"
              "drawbox=x=490:y=250:w=300:h=220:color=lime:t=fill:enable='gte(t,3)'")
    subprocess.run([
        executable('ffmpeg'), '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
        'testsrc2=size=1280x720:rate=30:duration=6', '-vf', marker,
        '-c:v', 'libx264', '-preset', 'veryfast', '-g', '48', '-pix_fmt', 'yuv420p', str(path),
    ], check=True, timeout=60)


def marker_visible(window):
    center = window.rect().center()
    image = window.screen().grabWindow(int(window.winId()), center.x(), center.y(), 1, 1).toImage()
    if image.isNull():
        raise RuntimeError('실험 창의 화면을 읽지 못했습니다.')
    color = image.pixelColor(0, 0)
    if color.red() > 175 and color.green() < 45 and color.blue() < 45:
        raise RuntimeError('이어 볼 위치보다 앞선 장면이 표시됐습니다.')
    return color.green() > 175 and color.red() < 45 and color.blue() < 45


def wait_for(condition, failure):
    deadline = perf_counter() + 10
    while not condition():
        if perf_counter() > deadline:
            raise RuntimeError(failure)
        QTest.qWait(2)


def trial(window, path, preload):
    import mpv

    surface = QWidget(window)
    surface.setGeometry(window.rect())
    surface.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
    ready = Event()
    player = None
    try:
        QTest.qWait(40)
        if marker_visible(window):
            raise RuntimeError('직전 장면이 남아 있습니다.')
        # 가상 X 서버에서도 mpv가 별도 창을 띄우지 않도록 drive_app.py와 같은 출력을 쓴다.
        options = {'vo': 'x11'} if QApplication.platformName() == 'xcb' else {}
        started = perf_counter()
        if not preload:
            surface.show()
        player = mpv.MPV(wid=str(int(surface.winId())), config=False, audio=False, osc=False, keep_open=True,
                         input_default_bindings=False, input_vo_keyboard=False, hwdec=HWDEC, pause=preload, **options)
        player.event_callback('playback-restart')(lambda _event: ready.set())
        player.start = 3.0
        player.loadfile(str(path))
        if preload:
            wait_for(ready.is_set, '이어 볼 장면을 미리 열지 못했습니다.')
            if marker_visible(window):
                raise RuntimeError('재생을 요청하기 전에 화면에 장면이 노출됐습니다.')
            requested = perf_counter()
            surface.show()
            player.pause = False
        else:
            requested = started
        wait_for(lambda: marker_visible(window), '이어 볼 장면이 보이지 않습니다. 실험 창이 가려졌는지 확인하세요.')
        shown = perf_counter()
        wait_for(lambda: (player.time_pos or 0) > 3.05, '첫 장면 이후에 재생이 진행되지 않습니다.')
        return round((requested - started) * 1000, 2), round((shown - requested) * 1000, 2)
    finally:
        if player is not None:
            player.terminate()
        surface.close()
        surface.deleteLater()


def compare(window, path, runs):
    direct, preparation, prepared = [], [], []
    # 각 방식의 첫 실행은 준비용이다. 이후 실행 순서도 매번 뒤집는다.
    for pair in range(runs + 1):
        for preload in ((False, True) if pair % 2 == 0 else (True, False)):
            lead, delay = trial(window, path, preload)
            if pair:
                if preload:
                    preparation.append(lead)
                    prepared.append(delay)
                else:
                    direct.append(delay)
    return {'direct': summary(direct), 'preparation': summary(preparation), 'prepared': summary(prepared),
            'total_with_preparation': summary(round(a + b, 2) for a, b in zip(preparation, prepared, strict=True))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runs', type=int, default=8, help='방식별 측정 횟수. 각 첫 실행은 제외')
    args = parser.parse_args()
    if args.runs < 1:
        parser.error('--runs에는 1 이상의 정수를 지정하세요.')
    _prepare_mpv_runtime()
    app = QApplication([])
    if app.platformName() not in ('xcb', 'windows'):
        parser.error('Windows 또는 X11에서 실제 창으로 실행하세요.')
    window = QWidget()
    window.setWindowTitle('VideoCabinet 재생 준비 시간 측정')
    window.setFixedSize(960, 540)
    window.setStyleSheet('background: black')
    with TemporaryDirectory() as folder:
        path = Path(folder) / 'sample.mp4'
        make_video(path)
        window.show()
        QTest.qWait(100)
        print(json.dumps(compare(window, path, args.runs)))


if __name__ == '__main__':
    main()
