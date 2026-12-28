"""검색 미리보기(Search Preview)를 실제 창·mpv·키 입력으로 검사하고, 팝업 배치 화면을 남긴다.

실창: python scripts/check_search_preview.py --real --output .local/search-preview
화면: python scripts/check_search_preview.py --offscreen --output .local/search-preview
임시 데이터 폴더만 쓴다. 실창은 창이 활성인 동안 키보드·마우스에 손대지 않는다.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
mode = parser.add_mutually_exclusive_group(required=True)
mode.add_argument('--real', action='store_true')
mode.add_argument('--offscreen', action='store_true')
parser.add_argument('--output', type=Path, default=ROOT / '.local/search-preview')
args = parser.parse_args()
os.environ['QT_QPA_PLATFORM'] = 'offscreen' if args.offscreen else 'windows'
if args.offscreen:
    os.environ['QTWEBENGINE_CHROMIUM_FLAGS'] = '--disable-gpu'

from PySide6.QtCore import QEvent, QEventLoop, QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QFontDatabase, QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QWidget
from my_video_manager.web_thumbnail import register_thumbnail_scheme
register_thumbnail_scheme()
from my_video_manager.adapters import executable
from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation import TranslatedLine
from my_video_manager.ui import MainWindow

app = QApplication([])
if args.offscreen and os.name == 'nt':
    # Windows offscreen 플러그인은 시스템 글꼴을 자동으로 열거하지 않는다.
    for name in ('malgun.ttf', 'malgunbd.ttf'):
        QFontDatabase.addApplicationFont(str(Path(os.environ['WINDIR']) / 'Fonts' / name))
args.output.mkdir(parents=True, exist_ok=True)
directory = Path(tempfile.mkdtemp(prefix='fixture-', dir=args.output))
checks, unchecked, measured = [], [], {}
windows = []

LINES = ((10, 13, '첫 장면 대사'), (30, 37, '둘째 장면 대사'))
LONG_TITLE = '아주 긴 제목의 영상 ' + '이어지는 제목 ' * 24
SAVED = '하이라이트를 저장했습니다.'
KEY_GAP_MS = 50
DUPLICATE = '이미 저장된 하이라이트가 있습니다'
CANNOT_OPEN = '미리보기 실패: 영상을 열지 못했습니다'


class Media:
    durations = {}

    def read(self, path):
        return MediaInfo(self.durations.get(path.name, 60), 'mp4')

    def capture(self, path, destination, seconds):
        destination.write_bytes(b'')


class Transcriber:
    lines = {}

    def transcribe(self, path, spoken_language, *, cancellation, progress=None):
        lines = self.lines.get(path.name, LINES)
        return TranscriberResult('ko', tuple(TranscriptSegment(*line) for line in lines), model='large-v3')


def describe():
    if not windows:
        return ''
    window, popup = windows[-1], preview_of(windows[-1])
    state = dict(active=window.isActiveWindow(), tab=window.web_host.active_tab, plan=popup.plan, engine=popup.player is not None)
    if args.real:
        import ctypes
        title = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetWindowTextW(ctypes.windll.user32.GetForegroundWindow(), title, 256)
        state['foreground'] = title.value
        if popup.player is not None:
            engine = popup.player._player
            state.update(path=engine.path, position=engine.time_pos, paused=engine.pause, idle=engine.idle_active)
    return state


class Refiner:
    def translate(self, lines, language, **kwargs):
        return tuple(TranslatedLine(line.id, line.text) for line in lines)


def wait_until(predicate, what, timeout=20):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        app.processEvents()
        if predicate():
            return
        QTest.qWait(10)
    raise AssertionError(f'기다리던 일이 일어나지 않음: {what} · {describe()}')


def settle(ms):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def read(window, expression):
    result = []
    window.web_host.engine_page.runJavaScript(f'JSON.stringify({expression})', result.append)
    wait_until(lambda: bool(result), expression)
    return json.loads(result[0])


def open_search(core, size=(1100, 720), **options):
    window = MainWindow(core, **options)
    window.resize(*size)
    windows.append(window)
    window.show()
    window.raise_()
    window.activateWindow()
    wait_until(window.isActiveWindow, '앱 창 활성화')
    wait_until(lambda: window.web_host._frontend_ready, '웹 셸 준비')
    window.show_search()
    wait_until(lambda: read(window, "document.activeElement.id === 'search-query'"), '검색 칸 초점')
    return window


def search(window, text, count):
    read(window, "(() => { const input = document.getElementById('search-query'); input.focus(); "
         f"Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, {json.dumps(text)}); "
         "input.dispatchEvent(new Event('input', { bubbles: true })); return true })()")
    wait_until(lambda: read(window, "[document.querySelectorAll('#search-results [role=option]').length, "
                            "document.getElementById('search-results').getAttribute('aria-busy')]") == [count, 'false'],
               f'{text!r} 검색 결과 {count}개')
    read(window, "(document.getElementById('search-results').focus(), true)")


def close(window):
    window.tray.quit()
    window.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    windows.remove(window)


def preview_of(window):
    return window.web_host.controllers['search'].preview


def frames(window):
    return read(window, '''(() => {
      const box = e => { if (!e || !e.getClientRects().length) return null; const r = e.getBoundingClientRect(); return [r.left, r.top, r.right, r.bottom] }
      const list = document.getElementById('search-results')
      return { row: box(list.querySelector('[aria-selected=true]')), list: box(list),
               notice: box(document.querySelector('[data-slot=notice-layer]')), window: [0, 0, innerWidth, innerHeight] }
    })()''')


def assert_clear(window, label):
    shown = preview_of(window).surface.geometry()
    surface = [shown.x(), shown.y(), shown.x() + shown.width(), shown.y() + shown.height()]
    data = frames(window)

    def overlaps(other):
        return other and surface[0] < other[2] and other[0] < surface[2] and surface[1] < other[3] and other[1] < surface[3]
    assert not overlaps(data['row']), (label, surface, data)
    assert not overlaps(data['notice']), (label, surface, data)
    assert surface[0] >= 0 and surface[1] >= 0 and surface[2] <= data['window'][2] and surface[3] <= data['list'][3], (label, surface, data)
    return data


def make_video(name, seconds, *codecs):
    path = directory / name
    subprocess.run([executable('ffmpeg'), '-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
                    '-i', f'testsrc2=size=640x360:rate=24:duration={seconds}', '-f', 'lavfi',
                    '-i', f'sine=frequency=440:sample_rate=48000:duration={seconds}', *codecs,
                    '-pix_fmt', 'yuv420p', '-g', '24', '-shortest', '-y', str(path)], check=True, timeout=120)
    Media.durations[name] = seconds
    return path


class StillEngine:
    def __getattr__(self, name):
        return lambda *args, **kwargs: None

    def take_positions(self):
        return ((0.0, True),)

    def take_eof(self):
        return False


def notices(window):
    return read(window, "[...document.querySelectorAll('[data-slot=notice-layer] [data-slot=notice]')].map(e => e.innerText)")


def press(window, key, text='', *, up=False):
    kind = QEvent.Type.KeyRelease if up else QEvent.Type.KeyPress
    QApplication.sendEvent(window.web_host.view.focusProxy(), QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier, text))


def screens():
    many = tuple((n * 2, n * 2 + 1, f'많은 장면 {n:03}') for n in range(510))
    few = tuple((n * 20, n * 20 + 3, f'적은 장면 {n}' + (' 하나뿐인 대사' if n == 4 else '')) for n in range(9))
    names = {'많은 결과 영상.mp4': many, '적은 결과 영상.mp4': few, f'{LONG_TITLE.strip()}.mp4': ((5, 8, '긴 제목 장면 ' + '길게 이어지는 대사 ' * 30),)}
    for name, lines in names.items():
        (directory / name).write_bytes(name.encode())
        Media.durations[name], Transcriber.lines[name] = 1100, lines
    core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=directory / 'library.sqlite3',
                   transcriber=Transcriber(), translator=Refiner())
    core.set_minimum_duration(0)
    for name in names:
        core.add_file(directory / name)
    for video in core.videos():
        core.request_subtitles(video.id)
    while core.process_next_subtitle():
        pass
    while core.process_next_translation():
        pass
    core.prepare_search()
    window = open_search(core, player_factory=lambda surface: StillEngine())
    popup = preview_of(window)
    window.web_host.view.clearFocus()
    window.web_host.view.setFocus()
    wait_until(lambda: read(window, 'document.hasFocus()'), '웹 문서 초점')

    def select(key, active):
        press(window, key)
        press(window, key, up=True)
        wait_until(lambda: read(window, "document.getElementById('search-results').getAttribute('aria-activedescendant')") == f'search-result-{active}', f'{active}번째 결과 선택')

    def show(label):
        before = frames(window)
        press(window, Qt.Key.Key_Space, ' ')
        wait_until(lambda: popup.plan is not None and popup.surface.isVisible(), f'{label} 미리보기')
        picture = QLabel('대신 그림 (재생 표면)', popup.surface)
        picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        picture.setStyleSheet('background: #24506e; color: white')
        picture.resize(popup.surface.size())
        picture.show()
        return before, picture

    def capture(label, before, says=None):
        settle(250)
        assert says is None or any(says in text for text in notices(window)), (label, notices(window))
        data = assert_clear(window, label)
        assert (data['row'], data['list']) == (before['row'], before['list']), (label, before, data)
        shown = popup.surface.geometry()
        assert shown.width() >= 320, (label, shown)
        measured[label] = [shown.x(), shown.y(), shown.width(), shown.height()]
        picture = window.grab().toImage()
        assert (picture.width(), picture.height()) == (1100, 720)
        picture.save(str(args.output / f'{label}.png'))
        checks.append(f'1100×720: {label}')
        return measured[label]

    def hide(picture):
        press(window, Qt.Key.Key_Space, ' ', up=True)
        wait_until(lambda: popup.plan is None and not popup.surface.isVisible(), '미리보기 닫힘')
        picture.deleteLater()

    def preview(label):
        before, picture = show(label)
        capture(label, before)
        hide(picture)

    try:
        search(window, '적은 장면', 9)
        select(Qt.Key.Key_Home, 0)
        before, picture = show('first-row')
        place = capture('first-row', before)
        press(window, Qt.Key.Key_H, 'h')
        wait_until(lambda: any(SAVED in text for text in notices(window)), '저장 안내')
        assert capture('saved', before, SAVED) == place
        press(window, Qt.Key.Key_H, 'h')
        wait_until(lambda: any(DUPLICATE in text for text in notices(window)), '중복 안내')
        assert capture('duplicate', before, DUPLICATE) == place
        hide(picture)
        select(Qt.Key.Key_End, 8)
        preview('last-row-with-notices')
        window.web_host.highlight_undo.clear()
        window.statusBar().clearMessage()
        wait_until(lambda: not notices(window), '안내 사라짐')
        preview('last-row')
        search(window, '하나뿐인 대사', 1)
        preview('one-result')
        search(window, '긴 제목 장면', 1)
        preview('long-title')
        search(window, '많은 장면', 500)
        select(Qt.Key.Key_Home, 0)
        preview('500-first')
        select(Qt.Key.Key_End, 499)
        preview('500-last')
    finally:
        close(window)
        core.close()
    unchecked.append('offscreen에서는 mpv 영상 대신 그림을 놓았다. 영상이 웹 위에 보이는지는 --real이 본다.')


def viewing_rows():
    with sqlite3.connect(directory / 'library.sqlite3') as db:
        return db.execute('SELECT * FROM viewings ORDER BY rowid').fetchall()


def real():
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.windll.user32
    user32.GetForegroundWindow.restype = user32.WindowFromPoint.restype = user32.GetAncestor.restype = wintypes.HWND
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    ROOT_WINDOW, LEFT_DOWN, LEFT_UP = 2, 0x2, 0x4
    TOPMOST, NOT_TOPMOST, KEEP_PLACE_AND_FOCUS = -1, -2, 0x13
    SPACE, H, ESCAPE, DOWN, ENTER = 0x20, 0x48, 0x1B, 0x28, 0x0D

    def app_is_in_front():
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(owner))
        return owner.value == os.getpid()

    def bring_to_front(window):
        handle = int(window.winId())
        if user32.GetForegroundWindow() == handle:
            return
        user32.SetWindowPos(handle, TOPMOST, 0, 0, 0, 0, KEEP_PLACE_AND_FOCUS)
        try:
            frame = wintypes.RECT()
            user32.GetWindowRect(handle, ctypes.byref(frame))
            title_bar = wintypes.POINT(frame.left + 200, frame.top + 12)
            assert user32.GetAncestor(user32.WindowFromPoint(title_bar), ROOT_WINDOW) == handle, '앱 창의 제목 줄이 다른 창에 가려짐'
            user32.SetCursorPos(title_bar.x, title_bar.y)
            user32.mouse_event(LEFT_DOWN, 0, 0, 0, 0)
            user32.mouse_event(LEFT_UP, 0, 0, 0, 0)
            wait_until(lambda: user32.GetForegroundWindow() == handle, '앱 창을 앞으로 가져옴', timeout=5)
        finally:
            user32.SetWindowPos(handle, NOT_TOPMOST, 0, 0, 0, 0, KEEP_PLACE_AND_FOCUS)

    def key(vk, *, up=False):
        assert up or app_is_in_front(), f'다른 앱이 앞에 있어 키를 보내지 않음 · {describe()}'
        scan = user32.MapVirtualKeyW(vk, 0)
        user32.keybd_event(vk, scan, (0x1 if vk == DOWN else 0) | (0x2 if up else 0), 0)
        if up:
            settle(KEY_GAP_MS)

    def tap(vk):
        key(vk)
        key(vk, up=True)

    make_video('기준 영상.mp4', 60, '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac')
    codecs = {'HEVC+AC3': make_video('코덱 HEVC AC3.mkv', 10, '-c:v', 'libx265', '-preset', 'ultrafast', '-x265-params', 'log-level=error', '-c:a', 'ac3'),
              'H.264+DTS': make_video('코덱 H264 DTS.mkv', 10, '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'dca', '-strict', '-2')}
    broken = directory / '열 수 없는 영상.mkv'
    broken.write_bytes(b'not a video' * 100)
    core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=directory / 'library.sqlite3',
                   transcriber=Transcriber(), translator=Refiner())
    core.set_minimum_duration(0)
    core.audio.set_volume(5)
    for path in (directory / '기준 영상.mp4', *codecs.values(), broken):
        core.add_file(path)
    video = next(video for video in core.videos() if video.title.startswith('기준'))
    core.playback.start(video.id, 0)
    core.playback.report(20)
    core.playback.end()
    core.request_subtitles(video.id)
    while core.process_next_subtitle():
        pass
    while core.process_next_translation():
        pass
    core.prepare_search()
    before = viewing_rows(), core.viewing_status_map(), core.video_viewing_statistics()

    window = open_search(core)
    popup = preview_of(window)
    try:
        bring_to_front(window)
        search(window, '장면 대사', 2)

        def focused():
            return read(window, 'document.activeElement.id') == 'search-results' and window.isActiveWindow()

        def position():
            return popup.player._player.time_pos if popup.player is not None else None

        def moving(span, what):
            wait_until(lambda: position() is not None and span[0] - 0.1 <= position() <= span[1] + 0.2, f'{what} 재생 시작')
            first = position()
            wait_until(lambda: (position() or 0) > first + 0.5, f'{what} 재생 위치 움직임')

        def closed(what):
            wait_until(lambda: popup.plan is None and (popup.surface is None or not popup.surface.isVisible())
                       and read(window, "!document.querySelector('[data-slot=search-preview]')"), what)
            if popup.player is not None:
                wait_until(lambda: popup.player._player.path is None, f'{what}: 파일 내림')

        assert focused()
        tap(SPACE)
        settle(1200)
        closed('빠르게 눌렀다 뗌')
        checks.append('엔진이 뜨기 전에 뗀 첫 Space: 팝업·파일이 남지 않음')

        started = time.perf_counter()
        key(SPACE)
        moving((9, 14), 'Space')
        measured['누름부터 0.5초 재생까지(초)'] = round(time.perf_counter() - started, 2)
        data = assert_clear(window, 'Space')
        assert focused()
        screen = window.screen()
        origin = window.web_host.mapToGlobal(QPoint(0, 0))
        picture = screen.grabWindow(0).toImage()
        ratio = picture.width() / screen.geometry().width()
        area = QRect(popup.surface.mapToGlobal(QPoint(0, 0)) - screen.geometry().topLeft(), popup.surface.size())
        shot = picture.copy(QRect(round(area.x() * ratio), round(area.y() * ratio), round(area.width() * ratio), round(area.height() * ratio)))
        colors = {shot.pixelColor(x, y).name() for x in range(5, shot.width(), 23) for y in range(5, shot.height(), 23)}
        assert len(colors) > 20, f'팝업에 영상이 보이지 않음: {sorted(colors)[:8]}'
        picture.copy(QRect(round((origin.x() - screen.geometry().x()) * ratio), round((origin.y() - screen.geometry().y()) * ratio),
                           round(window.web_host.width() * ratio), round(window.web_host.height() * ratio))).save(str(args.output / 'real-preview.png'))
        for _ in range(5):
            key(SPACE)
            settle(30)
        seen = []
        wait_until(lambda: seen.append(position() or 0) or (max(seen) > 13 and seen[-1] < 11), '구간 끝에서 처음으로', timeout=12)
        assert max(seen) <= 14.3 and frames(window)['list'] == data['list']
        key(SPACE, up=True)
        closed('Space를 뗌')
        assert focused()
        checks.append('Space 누름: 실제 mpv 재생·구간 되풀이·자동 반복 무시·뗌에서 닫힘·목록 초점 유지, 웹 위에 영상이 보임')

        key(SPACE)
        moving((9, 14), 'Esc 전')
        tap(ESCAPE)
        closed('Esc')
        assert focused() and window.web_host.active_tab == 'search'
        key(SPACE, up=True)
        key(SPACE)
        moving((9, 14), '선택 이동 전')
        tap(DOWN)
        closed('선택 이동')
        key(SPACE, up=True)
        checks.append('Esc·선택 이동에서 닫힘')

        key(SPACE)
        wait_until(lambda: popup.plan is not None, '다른 창 전 미리보기')
        other = QWidget()
        other.resize(200, 120)
        other.show()
        other.raise_()
        other.activateWindow()
        wait_until(other.isActiveWindow, '다른 창 활성화')
        closed('다른 창 활성화')
        key(SPACE, up=True)
        other.close()
        window.activateWindow()
        wait_until(focused, '앱 창으로 돌아옴')
        checks.append('다른 창 활성화에서 닫힘')

        for name in codecs:
            title = name.replace('.', '').replace('+', ' ')
            search(window, f'코덱 {title}', 2)
            key(SPACE)
            moving((0, 5), name)
            engine = popup.player._player
            wait_until(lambda: engine.audio_codec_name, f'{name} 소리 디코딩')
            measured[name] = [engine.video_format, engine.audio_codec_name]
            key(SPACE, up=True)
            closed(name)
        checks.append('HEVC+AC3, H.264+DTS 합성 영상의 소리·영상 재생')

        search(window, '열 수 없는 영상', 2)
        key(SPACE)
        tap(H)
        wait_until(lambda: any(CANNOT_OPEN in text for text in notices(window)), '열 수 없는 파일 안내')
        closed('열 수 없는 파일')
        tap(H)
        key(SPACE, up=True)
        assert focused() and not core.all_highlights()
        window.statusBar().clearMessage()
        checks.append('열 수 없는 파일: 팝업이 닫히고 까닭을 알리며 H가 저장하지 않음')

        search(window, '장면 대사', 2)
        key(SPACE)
        tap(H)
        wait_until(lambda: any(SAVED in text for text in notices(window)), 'H 저장 안내')
        assert [(h.start, h.end, h.note) for h in core.all_highlights()] == [(9, 14, None)]
        moving((9, 14), '바로 누른 H 뒤')
        tap(H)
        wait_until(lambda: any(DUPLICATE in text for text in notices(window)), 'H 중복 안내')
        assert len(core.all_highlights()) == 1 and popup.plan is not None
        assert_clear(window, 'H 안내')
        key(SPACE, up=True)
        closed('H 뒤 Space를 뗌')
        read(window, "(document.querySelector('[aria-label=\"하이라이트 저장 되돌리기\"] button').focus(), true)")
        tap(ENTER)
        wait_until(lambda: not core.all_highlights(), '되돌리기')
        wait_until(focused, '되돌린 뒤 목록 초점')
        checks.append('Space 직후 바로 누른 H의 저장·재생 중 H의 중복 안내·미리보기를 닫은 뒤 되돌리기·초점 복귀')

        key(SPACE)
        moving((9, 14), '탭 전환 전')
        player = popup.player
        window.navigate_web_tab('library')
        assert popup.player is None and popup.surface is None
        wait_until(lambda: not window.player_shutdown.pending and player._player.handle is None, '탭 전환 뒤 엔진 해제')
        key(SPACE, up=True)
        window.navigate_web_tab('search')
        wait_until(focused, '검색 목록 초점')
        key(SPACE)
        moving((9, 14), '종료 전')
        player = popup.player
    finally:
        key(SPACE, up=True)
        close(window)
    assert popup.player is None and player._player.handle is None
    checks.append('탭 전환과 앱 종료에서 엔진 해제')
    assert (viewing_rows(), core.viewing_status_map(), core.video_viewing_statistics()) == before
    checks.append('viewings·이어볼 위치·시청 통계 불변')
    core.close()


try:
    if args.real:
        real()
    else:
        screens()
    result = {'checks': checks, 'measured': measured, 'offscreen': args.offscreen, 'unchecked': unchecked}
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
finally:
    for window in tuple(windows):
        close(window)
