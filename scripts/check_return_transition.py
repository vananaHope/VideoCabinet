"""실제 mpv 목록 복귀를 앱 클라이언트 영역만 60fps로 기록한다.

python ~/.agent-orchestra/bin/desktop_lock.py run --owner issue-250 -- \
    .venv/Scripts/python.exe scripts/check_return_transition.py --kind dialog --count 10 --output .local/return-window

--maximized를 더해 최대화를 검사한다. 일반/키/정렬은 --kind plain/esc/sorted.
자료는 합성 자홍색 영상과 청록색 썸네일 전용이다. 일반 영상의 검은 장면 판정기가 아니다.
녹화의 PTS, phases.json의 wall_time, capture.log의 입력 start 시각을 함께 비교한다.
--analyze-only는 창을 띄우지 않고 기존 녹화에서 판정 후보와 contact sheet를 만든다.
"""

import argparse
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import faulthandler
import json
import os
from pathlib import Path
import re
import subprocess
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--kind', choices=('dialog', 'plain', 'esc', 'sorted'), default='dialog')
    parser.add_argument('--count', type=int, default=10)
    parser.add_argument('--maximized', action='store_true')
    parser.add_argument('--analyze-only', action='store_true')
    args = parser.parse_args()
    if not 1 <= args.count <= 20:
        parser.error('--count는 잠금의 15분 상한 안에 끝나도록 1~20으로 지정하세요.')
    args.output.mkdir(parents=True, exist_ok=True)
    os.environ['QT_QPA_PLATFORM'] = 'offscreen' if args.analyze_only else 'windows'
    from PySide6.QtWidgets import QApplication
    from my_video_manager.ui import MainWindow
    app = QApplication([])
    if args.analyze_only:
        analyze(args.output)
    else:
        faulthandler.dump_traceback_later(600, exit=True)
        try:
            capture(args, app, MainWindow)
        finally:
            faulthandler.cancel_dump_traceback_later()


def dialog_ready(state):
    """이전 뷰의 응답이나 작은 창으로 옮기는 도중의 레이아웃에 Esc를 보내지 않는다."""
    if not all(state.get(k) for k in ('moved', 'visible', 'settled', 'active', 'keyboard', 'content')):
        return False
    return state['viewport'] == state['view'] == state['content']


def capture(args, app, window_type):
    from PySide6.QtCore import QEventLoop, QTimer, Qt
    from PySide6.QtGui import QImage, QColor
    from PySide6.QtTest import QTest
    from my_video_manager.adapters import FFmpegMediaReader
    from my_video_manager.core import AppCore, MediaInfo
    from my_video_manager import web_return_frame

    def settle(ms):
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    def wait(predicate, label):
        deadline = time.monotonic() + 12
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError(f'조건 대기 시간 초과: {label}')
            settle(10)

    def javascript(code):
        values = []
        window.web_host.engine_page.runJavaScript(code, values.append)
        wait(lambda: bool(values), 'JavaScript 응답')
        return values[0]

    media = FFmpegMediaReader()
    data = args.output / 'data'
    data.mkdir(exist_ok=True)
    source = data / 'source.mp4'
    subprocess.run([media.ffmpeg, '-v', 'error', '-f', 'lavfi', '-i',
                    'color=c=0xcc44aa:s=640x360:r=30', '-t', '60', '-c:v', 'libx264',
                    '-preset', 'ultrafast', '-y', str(source)], check=True)

    class DemoMedia:
        def read(self, path):
            return MediaInfo(60, 'mp4')

        def capture(self, path, destination, seconds):
            image = QImage(320, 180, QImage.Format.Format_RGB32)
            image.fill(QColor('#22ccdd'))
            image.save(str(destination), 'JPG')

    core = AppCore(media=DemoMedia(), clock=lambda: datetime.now(timezone.utc), database=data / 'library.sqlite3')
    content = source.read_bytes()
    for index in range(61):
        path = data / f'card-{index:03}.mp4'
        # 끝의 식별자는 mp4 재생에 영향을 주지 않고 내용 기반 중복 등록만 피한다.
        path.write_bytes(content + f'fixture {index}'.encode())
        core.add_file(path)
    window = window_type(core)
    window.resize(1100, 720)
    window.move(40, 40)
    window.showMaximized() if args.maximized else window.show()
    user32 = ctypes.windll.user32
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.SetWindowPos(int(window.winId()), -1, 0, 0, 0, 0, 0x13)
    window.activateWindow()
    assert QTest.qWaitForWindowActive(window, 5000)
    wait(lambda: window.web_host._frontend_ready and 'library' in window.web_host._ready_pages
         and javascript("!!document.getElementById('library-grid')"), '라이브러리')
    settle(300)
    phases, results, images = [], [], {}
    current = [None]

    def log(name, **values):
        phases.append(dict(time=time.perf_counter(), wall_time=time.time(), run=current[0], name=name, **values))

    for target, name in ((window.web_host, 'finish_return'), (window.web_host, 'commit_return'),
                         (window.web_host, 'fail_return'), (window.web_host.dialogs, 'attach')):
        original = getattr(target, name)
        def traced(*args, _original=original, _name=name, **kwargs):
            log(_name + ':start')
            result = _original(*args, **kwargs)
            log(_name + ':end')
            return result
        setattr(target, name, traced)
    original_check = web_return_frame.has_frame_content
    def checked(image):
        started = time.perf_counter()
        result = original_check(image)
        log('frame-content', ready=result, check_ms=(time.perf_counter() - started) * 1000)
        # 판정 시각은 모두 남기되, 최대화된 창의 전체 이미지는 저장할 두 장만 보관한다.
        images.setdefault('first', image)
        images['last'] = image
        return result
    web_return_frame.has_frame_content = checked

    def close_highlights_dialog():
        # 녹화 중에는 웹 뷰를 대화상자 창으로 옮기는 데 400ms 넘게 걸리기도 한다.
        # 창과 웹 초점이 준비됐을 때만 Esc를 딱 한 번 보낸다.
        sent = False
        last = None
        presented = False

        def close_dialog(response):
            nonlocal sent, last, presented
            if not deadline.isActive():
                return
            container = window.web_host.dialogs.container
            proxy = window.web_host.view.focusProxy()
            state = json.loads(response) if response else {}
            view = window.web_host.view
            state.update(view=[view.width(), view.height()],
                         window=[window.width(), window.height()],
                         active=bool(container and container.isActiveWindow()),
                         keyboard=bool(proxy and proxy.hasFocus()))
            if state != last:
                log('dialog:probe', **state)
                last = state
            if not dialog_ready(state):
                probe.start(25)
                return
            if not presented:
                # 녹화에 실제로 보이는 대화상자를 남기고 닫기 직전에 초점을 다시 확인한다.
                presented = True
                log('dialog:shown')
                probe.start(130)
                return
            sent = True
            log('dialog:escape')
            QTest.keyClick(proxy, Qt.Key.Key_Escape)

        def probe_dialog():
            # data-dialog-container는 뷰를 옮기기 전에 설정된다. 먼저 Qt 창을 확인해야
            # 이동 전 페이지 응답과 이동 후의 Qt 초점이 섞이지 않는다.
            container = window.web_host.dialogs.container
            if not container or not container.isActiveWindow() or container.windowOpacity() < 1:
                probe.start(25)
                return
            window.web_host.engine_page.runJavaScript("""(() => {
                const dialog = document.activeElement?.closest('[role=dialog]')
                const rect = dialog?.getBoundingClientRect()
                return JSON.stringify({
                    moved: document.documentElement.dataset.dialogContainer === 'true',
                    visible: !!dialog?.getClientRects().length,
                    viewport: [innerWidth, innerHeight],
                    content: rect && [Math.ceil(rect.width), Math.ceil(rect.height)],
                    settled: dialog?.parentElement?.getAnimations().every(a => a.playState !== 'running')
                })
            })()""", close_dialog)

        probe = QTimer()
        probe.setSingleShot(True)
        probe.timeout.connect(probe_dialog)

        def timed_out():
            dialogs = window.web_host.dialogs
            log('dialog:timeout', moving=dialogs.moving, container=dialogs.container is not None, sent=sent)
            dialogs.pop()

        deadline = QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(timed_out)
        deadline.start(8000)
        probe.start(400)
        try:
            window.show_highlights()
            assert sent, f'대화상자 초점 준비 실패: {last}'
            assert deadline.isActive(), '대화상자 Esc 닫기 실패'
            assert core.playback.session is not None and not window.web_host.return_pending, 'Esc가 재생까지 닫음'
        finally:
            probe.stop()
            deadline.stop()
        log('dialog:closed')

    process = None
    try:
        for index in range(args.count):
            current[0] = f'{args.kind}-{index:02}'
            run = args.output / current[0]
            run.mkdir(exist_ok=True)
            images.clear()
            # 녹화를 시작한 뒤 가려진 웹 뷰에 추적기를 등록하면 최대화 상태에서
            # 응답이 늦어질 수 있다. 재생 전 목록에서 등록하고 판정은 복귀 요청부터 한다.
            javascript("""window.returnFrames=[];window.returnTrace=true;
                function trace(t){if(!window.returnTrace)return;
                window.returnFrames.push({time:performance.timeOrigin+t,
                    root:getComputedStyle(document.getElementById('root')).visibility,
                    scroll:document.getElementById('library-grid')?.scrollTop});requestAnimationFrame(trace)}
                requestAnimationFrame(trace)""")
            selected = core.videos()[25 if args.kind == 'sorted' else 0].id
            if args.kind == 'sorted':
                library = window.library_page
                library.set_view({**library.options, 'sort': 'viewed', 'descending': True})
                library.selected_id = selected
                library.refresh()
                settle(100)
                javascript("document.getElementById('library-grid').scrollTop=1800")
                javascript("document.getElementById('library-grid').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}))")
            else:
                window.play_video(selected, start=0)
            wait(lambda: core.playback.session is not None and core.playback.position > .5, '실제 mpv 재생')
            settle(200)
            rect, point = wintypes.RECT(), wintypes.POINT(0, 0)
            user32.GetClientRect(int(window.winId()), ctypes.byref(rect))
            user32.ClientToScreen(int(window.winId()), ctypes.byref(point))
            assert user32.GetForegroundWindow() == int(window.winId()), '활성 창 불일치'
            assert user32.GetWindowLongW(int(window.winId()), -20) & 8, 'TOPMOST 아님'
            with (run / 'capture.log').open('w') as stream:
                # 무손실 RGB로 녹화하면서 최대화 때 인코딩 부하로 놓치는 프레임을 줄인다.
                process = subprocess.Popen([media.ffmpeg, '-hide_banner', '-y', '-f', 'gdigrab',
                    '-framerate', '60', '-draw_mouse', '0', '-offset_x', str(point.x), '-offset_y', str(point.y),
                    '-video_size', f'{rect.right}x{rect.bottom}', '-i', 'desktop', '-c:v', 'libx264rgb', '-preset', 'ultrafast', '-crf', '0',
                    str(run / 'window.mkv')], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stream)
                log('capture:start', rect=[point.x, point.y, rect.right, rect.bottom])
                settle(550)
                if args.kind == 'dialog':
                    close_highlights_dialog()
                control = 'esc' if args.kind == 'esc' or (args.kind == 'dialog' and index % 2) else 'button'
                log('return:start', control=control)
                if control == 'esc':
                    QTest.keyClick(window.playback_page, Qt.Key.Key_Escape)
                else:
                    window.playback_page.back_button.click()
                log('return:end')
                wait(lambda: not window.web_host.return_pending, '복귀 완료')
                settle(500)
                raf = json.loads(javascript('window.returnTrace=false;JSON.stringify(window.returnFrames)'))
                process.communicate(b'q', timeout=10)
                assert process.returncode == 0, 'FFmpeg 녹화 실패'
                process = None
            for name, image in images.items():
                image.save(str(run / f'{name}-fbo.png'))
            results.append(dict(run=current[0], control=control, raf=raf,
                                playback_visible=window.playback_page.isVisible()))
            (args.output / 'results.json').write_text(json.dumps(results, indent=2), encoding='utf-8')
            (args.output / 'phases.json').write_text(json.dumps(phases, indent=2), encoding='utf-8')
            print(current[0], flush=True)
    finally:
        if process is not None:
            try:
                process.communicate(b'q', timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        web_return_frame.has_frame_content = original_check
        window.tray.quit()
        core.close()
        (args.output / 'phases.json').write_text(json.dumps(phases, indent=2), encoding='utf-8')


def classify_frame(rgb):
    """합성 영상·목록을 구별하고 두 배경색만 보이는 전환 프레임도 찾는다."""
    sample = rgb[::4, ::4]
    red, green, blue = sample[:, :, 0], sample[:, :, 1], sample[:, :, 2]
    video = float(((red > 150) & (blue > 110) & (green < 110)).mean())
    library = float(((red < 80) & (green > 140) & (blue > 150)).mean())
    if video > .08:
        kind = 'mixed' if library > .025 else 'video'
    elif library > .025:
        kind = 'library'
    else:
        # 이전 대화상자가 한쪽에 남아도 나머지 대부분이 흰 프레임이면 공백이다.
        # 목록에 회색 썸네일 자리가 보일 때는 직접 확인한다.
        dark = (red < 16) & (green < 16) & (blue < 16)
        white = (red > 240) & (green > 240) & (blue > 240)
        kind = 'blank' if (dark | white).mean() > .98 or white.mean() > .5 else 'inspect'
    return kind, video, library


def failed_return(frames):
    # 대화상자가 뜨는 동안에도 시험용 영상 위에 이전 목록의 썸네일이 노출되면 안 된다.
    if any(f['kind'] == 'mixed' for f in frames):
        return True
    kinds = [f['kind'] for f in frames if f['after_request']]
    # 목록이 나온 뒤에는 가운데만 비고 옆 패널이 남은 화면(inspect)도 실패다.
    return ('library' not in kinds or 'blank' in kinds
            or any(kind != 'library' for kind in kinds[kinds.index('library') + 1:]))


def analyze(directory):
    import av
    import numpy as np
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetrics, QImage, QPainter
    font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
    if os.name == 'nt':
        # Windows의 offscreen 플러그인은 설치된 글꼴을 자동으로 열거하지 않는다.
        font_id = QFontDatabase.addApplicationFont(str(Path(os.environ['WINDIR']) / 'Fonts' / 'consola.ttf'))
        if font_id >= 0:
            font = QFont(QFontDatabase.applicationFontFamilies(font_id)[0])
    font.setPointSize(10)
    if not all(QFontMetrics(font).inFont(char) for char in '0123456789. videolibraryinspectmx'):
        raise RuntimeError('contact sheet의 ASCII 라벨을 표시할 글꼴이 없습니다.')
    summary, incomplete = {}, []
    phases = json.loads((directory / 'phases.json').read_text(encoding='utf-8'))
    for movie in directory.glob('*/window.mkv'):
        request = next((item['wall_time'] for item in phases
                        if item['run'] == movie.parent.name and item['name'] == 'return:start'), None)
        if request is None:
            # 대화상자를 열지 못한 녹화가 있어도 완료한 나머지 회차는 모두 분석한다.
            incomplete.append(movie.parent.name)
            continue
        start = float(re.search(r'start: ([0-9.]+)', (movie.parent / 'capture.log').read_text()).group(1))
        frames, pictures = [], []
        with av.open(str(movie)) as container:
            for index, frame in enumerate(container.decode(video=0)):
                rgb = np.ascontiguousarray(frame.to_ndarray(format='rgb24'))
                kind, video, library = classify_frame(rgb)
                pts = float(frame.pts * frame.time_base)
                frames.append(dict(frame=index, pts=pts, kind=kind, video=video, library=library,
                                   after_request=start + pts >= request))
                image = QImage(rgb.data, rgb.shape[1], rgb.shape[0], rgb.strides[0], QImage.Format.Format_RGB888)
                pictures.append(image.scaled(330, 215, Qt.AspectRatioMode.KeepAspectRatio))
        if not frames:
            incomplete.append(movie.parent.name)
            continue
        transitions = [i for i, frame in enumerate(frames) if i and frame['kind'] != frames[i-1]['kind']
                       and (frame['after_request'] or frame['kind'] == 'mixed')]
        indices = sorted({j for i in transitions for j in range(max(0, i-2), min(len(frames), i+4))})
        if not indices:
            indices = [0, len(frames)-1]
        escape = next((item['wall_time'] for item in phases
                       if item['run'] == movie.parent.name and item['name'] == 'dialog:escape'), None)
        if escape is not None:
            shown = min(range(len(frames)), key=lambda i: abs(start + frames[i]['pts'] - (escape - .05)))
            indices = sorted(set(indices) | {shown})
        sheet = QImage(1320, 240*((len(indices)+3)//4), QImage.Format.Format_RGB32)
        sheet.fill(QColor('#555555'))
        painter = QPainter(sheet)
        painter.setFont(font)
        for order, index in enumerate(indices):
            x, y = order % 4 * 330, order // 4 * 240
            painter.drawImage(x, y, pictures[index])
            painter.setPen(QColor('white'))
            painter.drawText(x+3, y+232, f"{index} {frames[index]['pts']:.3f} {frames[index]['kind']}")
        painter.end()
        sheet.save(str(movie.parent / 'contact.png'))
        summary[movie.parent.name] = dict(transitions=[frames[i] for i in transitions], frames=frames)
        print(movie.parent.name, json.dumps(summary[movie.parent.name]['transitions']))
    (directory / 'frame-analysis.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    if incomplete:
        raise AssertionError(f'복귀 요청이나 녹화 프레임이 없습니다: {incomplete}')
    if not summary:
        raise AssertionError('분석할 복귀 녹화가 없습니다.')
    failed = [run for run, row in summary.items() if failed_return(row['frames'])]
    if failed:
        raise AssertionError(f'대화상자 또는 목록 복귀 중 빈 화면, 겹침, 영상 재노출 또는 목록 누락: {failed}')


if __name__ == '__main__':
    main()
