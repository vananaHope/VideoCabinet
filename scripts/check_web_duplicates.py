"""통계의 복사본 지표에서 중복 정리(복사본·유사 영상)까지, 실제 웹 화면과 키보드로 검사한다.

화면: python scripts/check_web_duplicates.py --offscreen --output .local/screens-611
실창: python scripts/check_web_duplicates.py --real
영상·데이터베이스는 OS 임시 폴더에 만든다. 장면 색인은 모델 없이 정해 둔 벡터를 쓴다. 실창은 만든 파일 둘(복사본 하나, 유사 영상 하나)을 실제 휴지통으로 옮겨 확인하고 그 항목만 지운다.
실창은 창이 활성인 동안 키보드·마우스에 손대지 않는다.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

for stream in (sys.stdout, sys.stderr):
    stream.reconfigure(encoding='utf-8', errors='replace')

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
mode = parser.add_mutually_exclusive_group(required=True)
mode.add_argument('--real', action='store_true')
mode.add_argument('--offscreen', action='store_true')
parser.add_argument('--output', type=Path, default=ROOT / '.local/screens-611')
PARTS = 'keyboard', 'screens', 'many', 'near', 'near-clean', 'near-many'
parser.add_argument('--part', choices=PARTS, help='offscreen 검사 가운데 하나만. 없으면 모두 동시에 돌린다')
args = parser.parse_args()
if args.offscreen and not args.part:
    runs = [subprocess.Popen([sys.executable, __file__, *sys.argv[1:], '--part', part]) for part in PARTS]
    sys.exit(max(abs(run.wait()) for run in runs))
os.environ['QT_QPA_PLATFORM'] = 'offscreen' if args.offscreen else 'windows'
if args.offscreen:
    os.environ['QTWEBENGINE_CHROMIUM_FLAGS'] = '--disable-gpu'
if not shutil.which('ffprobe'):
    os.environ['PATH'] = str(ROOT / '.runtime/ffmpeg') + os.pathsep + os.environ['PATH']

import numpy as np
from PySide6.QtCore import QEvent, QEventLoop, QPoint, Qt, QTimer
from PySide6.QtGui import QFontDatabase, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from my_video_manager.web_thumbnail import register_thumbnail_scheme
register_thumbnail_scheme()
from my_video_manager.adapters import FFmpegMediaReader
from my_video_manager.core import AppCore, MediaInfo
from my_video_manager.media import MediaCodecs
from my_video_manager.trash import RecycleBin
from my_video_manager.ui import MainWindow
from real_input import RealInput, windows_user32

app = QApplication([])
if args.offscreen and os.name == 'nt':
    # Windows offscreen 플러그인은 시스템 글꼴을 자동으로 열거하지 않는다.
    for name in ('malgun.ttf', 'malgunbd.ttf'):
        QFontDatabase.addApplicationFont(str(Path(os.environ['WINDIR']) / 'Fonts' / name))
args.output.mkdir(parents=True, exist_ok=True)
directory = Path(tempfile.mkdtemp(prefix='mvm-duplicates-')).resolve()
checks, measured = [], {}

SRT = '1\n00:00:01,000 --> 00:00:02,000\n안녕\n'
LONG_FOLDER = '아주 긴 폴더 이름이 이어지는 자리 ' * 3
PAGE = 'main[aria-label="폴더 관리"]'
SECTION = '#folders-section'
HEADERS = '[data-duplicate-group] > button'
DIALOG = '[role=alertdialog]'
NEAR = '#near-duplicates'
NEAR_GROUP = '[data-near-duplicate-group]'
DISMISSAL = '[data-dismissal]'
NOTICES = '[data-folders-notices]'
CLEAN = '휴지통으로 옮기기…'
NEAR_CONFIRM = '휴지통으로 옮기고 합치기'
LENGTH_WARNING = '재생 길이 차이로 병합된 하이라이트 시각이 미세하게 어긋날 수 있습니다'
# 라디오는 화살표 키를 누르고 있는 동안 옮겨 간 항목을 고른다. 사람이 누르는 만큼 눌렀다 뗀다.
HOLD = 40
METRIC = 'main[aria-label=통계] dd button'
VK = {'Tab': 0x09, 'Return': 0x0D, 'Shift': 0x10, 'Control': 0x11, 'Escape': 0x1B, 'Space': 0x20, 'Up': 0x26, 'Down': 0x28, '6': 0x36, '7': 0x37}


class Media:
    def __init__(self):
        self.gate, self.codecs, self.info = {}, {}, {}
        self.scene = (0, 0, 1, 0)

    def read(self, path):
        return self.info.get(path, MediaInfo(5400, 'matroska', 1920, 1080))

    def capture(self, path, destination, seconds):
        image = QImage(320, 180, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.darkCyan)
        image.save(str(destination), 'JPG')

    def read_codecs(self, path, *, cancellation):
        gate = self.gate.get(path)
        while gate and not gate.wait(0.02):
            if cancellation.is_set():
                raise OSError('취소했습니다.')
        result = self.codecs.get(path, MediaCodecs('h264', ('aac',)))
        if isinstance(result, Exception):
            raise result
        return result

    def scene_frames(self, path, *, start, interval, size, cancellation, hardware=False):
        yield 0.0, bytes(size * size * 3)

    def prepare_images(self, acceleration):
        return 'cpu'

    def encode_images(self, pixels):
        return np.array([self.scene], dtype=np.float32)

    def release_images(self):
        pass


class FolderTrash:
    def __init__(self, folder):
        self.folder, self.refused, self.gate, self.moving = folder, {}, None, lambda path: None
        folder.mkdir()

    def prepare(self, path):
        def move():
            if self.gate:
                self.gate.wait(10)
            self.moving(path)
            if path in self.refused:
                raise OSError(self.refused[path])
            path.rename(self.folder / f'{len(list(self.folder.iterdir()))}-{path.name}')
        return move


class RealTrash:
    def __init__(self):
        self.moved, self.bin = [], RecycleBin()

    def prepare(self, path):
        move = self.bin.prepare(path)
        return lambda: self.moved.append((path, move()))


class Player:
    def __init__(self, surface):
        pass

    def play(self, *args, **kwargs):
        pass

    def close(self):
        pass

    def take_positions(self):
        return []

    def take_eof(self):
        return False

    def execute(self, command):
        pass


class App:
    def __init__(self, core):
        self.core = core
        self.window = MainWindow(core, player_factory=Player)
        self.window.resolutions.shutdown()
        self.window.resize(1100, 720)
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()
        self.host = self.window.web_host
        self.real_input = RealInput(windows_user32()) if args.real else None
        self.wait(lambda: self.host._frontend_ready and {'folders', 'statistics'} <= self.host._ready_pages, 'React 초기화')

    def __enter__(self):
        return self

    def __exit__(self, *error):
        if error[0] and args.offscreen:
            self.window.grab().save(str(args.output / f'failed-{args.part}.png'))
        self.window.tray.quit()
        self.window.wait_for_database_workers()
        self.window.deleteLater()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()
        self.core.close()

    def settle(self, milliseconds=200):
        loop = QEventLoop()
        QTimer.singleShot(milliseconds, loop.quit)
        loop.exec()

    def wait(self, predicate, what, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            app.processEvents()
            if predicate():
                return
            # QTest.qWait는 GIL을 쥔 채 기다려 배경 스레드의 Python 계산이 나아가지 못한다.
            self.settle(20)
        raise AssertionError(f'기다리던 일이 일어나지 않음: {what} · 초점: {self.focus_name()}')

    def focus_name(self):
        values = []
        self.host.engine_page.runJavaScript('document.activeElement?.outerHTML.slice(0, 200)', values.append)
        self.settle(300)
        return values

    def js(self, script):
        values = []
        self.host.engine_page.runJavaScript(script, values.append)
        self.wait(lambda: bool(values), script)
        return values[0]

    def text(self, selector):
        return self.js(f'document.querySelector({json.dumps(selector)})?.innerText ?? ""')

    def count(self, selector):
        return self.js(f'document.querySelectorAll({json.dumps(selector)}).length')

    def focused(self, selector):
        return self.js(f'!!document.activeElement?.matches({json.dumps(selector)})')

    def show(self, selector):
        self.js(f'document.querySelector({json.dumps(selector)}).scrollIntoView({{block: "center"}})')

    def button(self, text, inside='body'):
        found = self.js(f'''(() => {{ document.querySelectorAll('[data-check]').forEach(e => e.removeAttribute('data-check'))
          const e = [...document.querySelectorAll({json.dumps(inside)} + ' button')].find(e => e.textContent === {json.dumps(text)} && e.getClientRects().length)
          e?.setAttribute('data-check', ''); return !!e }})()''')
        assert found, f'단추가 없음: {text}'
        return '[data-check]'

    def point(self, selector):
        x, y = json.loads(self.js(f'''JSON.stringify((() => {{ const e = document.querySelector({json.dumps(selector)}); e.scrollIntoView({{block: 'nearest'}})
          const r = e.getBoundingClientRect(); return [r.x + r.width / 2, r.y + r.height / 2] }})())'''))
        return QPoint(int(x), int(y))

    def click(self, selector):
        self.window.activateWindow()
        self.host.view.setFocus()
        QTest.mouseClick(self.host.view.focusProxy(), Qt.MouseButton.LeftButton, pos=self.point(selector))
        self.settle()

    def hover(self, selector):
        QTest.mouseMove(self.host.view.focusProxy(), self.point(selector))
        self.settle(300)

    def key(self, name, *modifiers):
        if self.real_input:
            assert self.window.isActiveWindow(), '검사 창이 활성 창이 아닙니다'
            held = [VK[modifier] for modifier in modifiers]
            try:
                for vk in (*held, VK[name]):
                    self.real_input.key(vk)
                self.settle(HOLD)
            finally:
                for vk in (VK[name], *reversed(held)):
                    self.real_input.key(vk, up=True)
        else:
            flags = Qt.KeyboardModifier.NoModifier
            for modifier in modifiers:
                flags |= getattr(Qt.KeyboardModifier, f'{modifier}Modifier')
            widget, key = QApplication.focusWidget(), getattr(Qt.Key, f'Key_{name}')
            QTest.keyPress(widget, key, flags)
            self.settle(HOLD)
            QTest.keyRelease(widget, key, flags)
        self.settle(120)

    def tab_to(self, selector, limit=40):
        for _ in range(limit):
            self.key('Tab')
            if self.focused(selector):
                return
        raise AssertionError(f'Tab으로 닿지 않음: {selector} · 초점: {self.focus_name()}')

    def capture(self, name):
        if not args.offscreen:
            return
        self.settle()
        image = self.window.grab().toImage()
        assert (image.width(), image.height()) == (1100, 720)
        assert self.js('document.documentElement.scrollWidth <= innerWidth'), f'{name}: 화면이 가로로 넘칩니다'
        assert self.js(f'(e => !e || e.scrollWidth <= e.clientWidth)(document.querySelector("{SECTION}"))'), f'{name}: 목록이 가로로 넘칩니다'
        image.save(str(args.output / f'{name}.png'))

    def location(self, path):
        return f'[data-duplicate-location={json.dumps(str(path), ensure_ascii=False)}]'

    def kept(self, path):
        return self.js(f'document.querySelector({json.dumps(self.location(path) + " [role=checkbox]")}).getAttribute("aria-checked")') == 'true'

    def open_duplicates(self):
        self.host.controllers['folders'].open_section('duplicates')
        self.wait(lambda: self.count(f'{SECTION} [data-slot=skeleton]') == 0 and '중복 정리' in self.text('[aria-label="폴더 관리 구역"] [aria-current=page]'), '중복 정리 구역')

    def open_inventory(self):
        self.window.navigate_web_tab('statistics')
        self.click('nav[aria-label="통계 구역"] [data-tab=inventory]')
        self.wait(lambda: '복사본 있는 영상' in self.text('main[aria-label=통계]') and not self.count('main[aria-label=통계] [data-slot=skeleton]'), '통계 결과')
        self.js('[...document.querySelectorAll("main[aria-label=통계] dt")].find(e => e.textContent === "복사본 있는 영상").scrollIntoView({block: "center"})')


def open_core(name, media, trash):
    folder = directory / name
    folder.mkdir(exist_ok=True)
    core = AppCore(media=media, clock=lambda: datetime.now(timezone.utc), database=folder / 'library.sqlite3', trash=trash,
                   scene_encoder=media if isinstance(media, Media) else None)
    core.set_minimum_duration(0)
    return core, folder


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode())
    return path


def add_copies(core, content, *paths):
    for path in paths:
        core.add_file(write(path, content))


def index_scenes(core, title, vector):
    video = next(video for video in core.videos() if video.title == title)
    store = core._scenes.store()
    store.append(video.fingerprint, [0.0], [np.array(vector, dtype=np.float32)], 2.0)
    assert store.finish(video.fingerprint, 2.0)
    return video.id


def locations(core):
    with sqlite3.connect(core.database) as db:
        found = {Path(path) for path, in db.execute('SELECT path FROM locations')}
    db.close()
    return found


def keyboard(ui, kept, moved, shown_codec):
    ui.key('6', 'Control')
    ui.wait(lambda: ui.host.active_tab == 'statistics' and ui.count('main[aria-label=통계] [data-slot=chart]') > 0, 'Ctrl+6 통계')
    ui.wait(lambda: ui.focused('nav[aria-label="통계 기간"] button'), '통계 시작 초점')
    ui.tab_to('nav[aria-label="통계 구역"] [data-tab=inventory]')
    ui.key('Space')
    ui.tab_to(METRIC)
    ui.capture('statistics-metric-focus')
    ui.key('Return')
    ui.wait(lambda: ui.host.active_tab == 'folders' and ui.focused(SECTION), '지표 Enter 뒤 중복 정리 구역 초점')
    ui.wait(lambda: ui.count(HEADERS) == 1, '복사본 그룹')
    checks.append('Ctrl+6 → Tab·Space·Enter로 복사본 지표 → 중복 정리 구역에 초점')

    ui.tab_to(HEADERS)
    ui.capture('group-focus')
    ui.key('Return')
    ui.wait(lambda: ui.text(ui.location(moved)).count(shown_codec) and ui.text(ui.location(kept)).count(shown_codec), '펼친 그룹의 코덱')
    assert ui.kept(moved) and not ui.kept(kept)
    ui.tab_to(ui.location(moved) + ' [role=checkbox]')
    ui.key('Space')
    assert ui.kept(moved), '마지막 남길 위치가 해제됐습니다'
    assert '하나는 있어야' in ui.text(ui.location(moved))
    ui.tab_to(ui.location(kept) + ' [role=checkbox]')
    ui.key('Space')
    assert ui.kept(kept) and ui.kept(moved)
    assert '모든 위치를 남기기로' in ui.text('[data-duplicate-group]')
    ui.key('Tab', 'Shift')
    ui.key('Space')
    assert ui.kept(kept) and not ui.kept(moved)
    checks.append('Tab·Space로 남길 위치 바꾸기, 마지막 남길 위치는 해제되지 않고 까닭이 보임')

    ui.tab_to(ui.button(CLEAN))
    ui.key('Return')
    ui.wait(lambda: ui.count(DIALOG) == 1, '확인 대화상자')
    ui.settle(300)
    assert str(moved) in ui.text(f'{DIALOG} [aria-label="휴지통으로 옮길 파일"]') and str(kept) in ui.text(f'{DIALOG} [aria-label="남길 파일"]')
    assert '영구 삭제가 아니라 휴지통' in ui.text(DIALOG) and '휴지통으로 옮길 파일 1개' in ui.text(DIALOG)
    ui.key('Escape')
    ui.wait(lambda: ui.count(DIALOG) == 0 and ui.focused('[data-check]'), 'Esc 뒤 연 단추로 초점 복귀')
    assert moved.is_file() and kept.is_file() and {moved, kept} <= locations(ui.core)
    ui.key('Return')
    ui.wait(lambda: ui.count(DIALOG) == 1, '확인 대화상자 다시 열기')
    ui.settle(300)
    ui.tab_to(ui.button('휴지통으로 옮기기', DIALOG))
    ui.capture('confirm-focus')
    ui.key('Return')
    ui.wait(lambda: '휴지통으로 옮겼습니다' in ui.text('[data-folders-notices]'), '정리 결과 안내')
    ui.wait(lambda: ui.count(HEADERS) == 0 and '정리할 복사본이 없습니다' in ui.text(SECTION), '정리한 그룹이 사라짐')
    ui.wait(lambda: ui.focused(SECTION), '사라진 그룹의 초점이 구역으로 옮겨짐')
    assert not moved.exists() and kept.is_file()
    assert moved not in locations(ui.core) and kept in locations(ui.core)
    checks.append('확인 대화상자 Esc(아무것도 옮기지 않음·초점 복귀) → Tab·Enter 실행 → 파일·DB·목록·초점')
    ui.capture('cleaned')
    ui.tab_to('[data-folders-notices] button[aria-label="안내 닫기"]')
    ui.key('Return')
    ui.wait(lambda: '휴지통으로 옮겼습니다' not in ui.text(PAGE) and ui.focused(SECTION), '안내를 닫은 뒤 초점')
    checks.append('정리 안내를 키보드로 닫은 뒤 구역에 초점')
    ui.key('6', 'Control')
    ui.wait(lambda: '복사본 있는 영상\n0개' in ui.text('main[aria-label=통계]'), '통계 지표 갱신')
    assert ui.count(METRIC) == 0
    ui.capture('statistics-after')
    checks.append('정리 뒤 통계의 복사본 지표가 0개이고 링크가 아님')


def check_keyboard_offscreen():
    core, folder = open_core('keyboard', Media(), FolderTrash(directory / 'keyboard-trash'))
    moved, kept = folder / 'a.mkv', folder / '보관/사본.mkv'
    add_copies(core, '키보드', moved, kept)
    with App(core) as ui:
        keyboard(ui, kept, moved, 'H.264 · AAC')


def check_screens():
    media, trash = Media(), FolderTrash(directory / 'screens-trash')
    core, folder = open_core('screens', media, trash)
    with App(core) as ui:
        ui.open_inventory()
        assert ui.count(METRIC) == 0
        ui.capture('statistics-empty')
        read = core.duplicate_groups

        def broken():
            raise sqlite3.OperationalError('디스크를 읽지 못했습니다')
        core.duplicate_groups = broken
        ui.open_duplicates()
        ui.wait(lambda: '복사본 목록을 읽지 못했습니다' in ui.text(SECTION), '읽기 실패')
        assert '디스크를 읽지 못했습니다' in ui.text('[data-folders-notices]')
        ui.capture('groups-failed')
        core.duplicate_groups = read
        ui.click(ui.button('다시 불러오기'))
        ui.wait(lambda: '정리할 복사본이 없습니다' in ui.text(SECTION), '다시 불러오기')
        assert '디스크를 읽지 못했습니다' not in ui.text('[data-folders-notices]')
        checks.append('목록을 읽지 못하면 까닭과 다시 불러오기가 보이고, 성공하면 오류 안내가 사라짐')
        ui.capture('groups-0')
        checks.append('그룹 0개: 지표는 링크가 아니고 구역은 빈 안내')

        long = [folder / LONG_FOLDER.strip() / f'{index}' / ('긴 파일 이름 ' * 8 + '.mkv') for index in range(3)]
        subtitled = [folder / '원본/자막 있는 영상.mkv', folder / '정리한 폴더/자막 있는 영상.mkv']
        add_copies(core, '긴 경로' * 4000, *long)
        subtitled[0].parent.mkdir(parents=True)
        for suffix in ('ko.srt', 'en.srt'):
            write(subtitled[0].with_suffix(f'.{suffix}'), SRT)
        add_copies(core, '자막' * 2000, *subtitled)
        plain = [folder / '짧은.mkv', folder / '사본/짧은.mkv']
        add_copies(core, '짧은', *plain)
        core.add_file(write(folder / '하나뿐.mkv', '하나뿐'))
        core.scan()
        ui.window.refresh()
        ui.open_inventory()
        assert ui.text(METRIC) == '3개'
        ui.capture('statistics-metric')
        ui.hover(METRIC)
        ui.capture('statistics-metric-hover')
        ui.click(METRIC)
        ui.wait(lambda: ui.host.active_tab == 'folders' and ui.focused(SECTION) and ui.count(HEADERS) == 3, '지표를 누른 뒤 중복 정리')
        assert '중복 정리 3' in ui.text('[aria-label="폴더 관리 구역"] [aria-current=page]')
        ui.capture('groups-few')
        checks.append('통계 지표를 누르면 중복 정리 구역이 열리고 그룹 수가 같음')

        header = lambda index: f'[data-duplicate-group]:nth-child({index}) > button'
        ui.hover(header(2))
        ui.capture('group-hover')
        gate = threading.Event()
        media.gate[long[0]] = media.gate[long[1]] = gate
        media.codecs = {long[0]: MediaCodecs('hevc', ('ac3', 'dts')), long[1]: OSError('파일이 손상됐거나 영상이 아닙니다.')}
        long[2].unlink()
        ui.click(header(1))
        ui.wait(lambda: '코덱 읽는 중' in ui.text(ui.location(long[0])), '코덱 읽는 중')
        ui.capture('codecs-reading')
        gate.set()
        ui.wait(lambda: 'HEVC · AC3, DTS' in ui.text(ui.location(long[0])), '읽은 코덱')
        ui.wait(lambda: '코덱을 읽지 못함' in ui.text(ui.location(long[1])), '읽지 못한 코덱')
        ui.wait(lambda: '파일 없음' in ui.text(ui.location(long[2])), '없는 파일')
        ui.show(ui.location(long[2]))
        ui.capture('codecs-read-failed-missing')
        checks.append('펼친 그룹의 코덱: 읽는 중·읽음·읽지 못함·파일 없음')

        ui.click(header(2))
        ui.wait(lambda: ui.count(ui.location(subtitled[0])) == 1, '둘째 그룹 펼치기')
        assert ui.count('[data-duplicate-location]') == 2, '그룹은 한 번에 하나만 펼칩니다'
        assert ui.kept(subtitled[0]) and '외부 자막 2개' in ui.text(ui.location(subtitled[0]))
        ui.click(ui.location(subtitled[1]) + ' [role=checkbox]')
        ui.click(ui.location(subtitled[0]) + ' [role=checkbox]')
        assert ui.kept(subtitled[1]) and not ui.kept(subtitled[0])
        ui.capture('keep-changed')
        ui.click(ui.button(CLEAN))
        ui.wait(lambda: ui.count(DIALOG) == 1, '확인 대화상자')
        ui.settle(300)
        assert '자막 파일은 그대로 두지만 이 영상과의 연결이 끊깁니다' in ui.text(DIALOG)
        ui.capture('confirm-subtitles')
        ui.key('Escape')
        ui.wait(lambda: ui.count(DIALOG) == 0, '대화상자 닫힘')
        checks.append('외부 자막이 있는 위치를 남기고, 바꾸면 확인 창이 연결 끊김을 알림')

        write(long[2], '긴 경로' * 4000)
        ui.click(ui.button(CLEAN))
        ui.wait(lambda: ui.count(DIALOG) == 1, '확인 대화상자')
        added = write(subtitled[0].with_suffix('.ja.srt'), SRT)
        core.scan()
        ui.window.refresh()
        ui.wait(lambda: '확인하는 동안 이 영상이 바뀌었습니다' in ui.text(DIALOG), '바뀐 그룹 안내')
        ui.capture('confirm-outdated')
        ui.click(ui.button('휴지통으로 옮기기', DIALOG))
        ui.js('document.querySelector("[data-check]").focus()')
        ui.key('Return')
        assert ui.count(DIALOG) == 1 and ui.window.worker is None and subtitled[0].is_file()
        ui.key('Escape')
        ui.wait(lambda: ui.count(DIALOG) == 0, '대화상자 닫힘')
        ui.click(ui.button(CLEAN))
        ui.wait(lambda: added.name in ui.text(DIALOG), '다시 연 확인 창의 끊길 자막')
        ui.settle(300)
        ui.click(ui.button('휴지통으로 옮기기', DIALOG))
        ui.wait(lambda: '휴지통으로 옮겼습니다' in ui.text('[data-folders-notices]'), '다시 확인한 정리')
        assert not subtitled[0].exists() and subtitled[1].is_file() and added.is_file()
        ui.click('[data-folders-notices] button[aria-label="안내 닫기"]')
        checks.append('확인 창이 열린 동안 자막이 늘면 실행할 수 없고, 다시 확인하면 새 자막까지 알린 뒤 정리함')

        trash.refused = {long[2]: '휴지통으로 옮기지 못했습니다. 다른 프로그램이 파일을 쓰고 있거나 휴지통이 없는 드라이브인지 확인하세요.'}
        ui.click(header(1))
        ui.wait(lambda: ui.count(ui.location(long[0])) == 1, '첫 그룹 펼치기')
        ui.click(ui.button(CLEAN))
        ui.wait(lambda: ui.count(DIALOG) == 1, '확인 대화상자')
        ui.settle(300)
        ui.capture('confirm-long')
        trash.gate = threading.Event()
        ui.click(ui.button('휴지통으로 옮기기', DIALOG))
        ui.wait(lambda: '중복 정리 중' in ui.text(PAGE), '정리 중 표시')
        assert ui.js('document.getElementById("folders-add").disabled')
        ui.settle(300)
        ui.capture('cleaning')
        trash.gate.set()
        ui.wait(lambda: '확인하세요' in ui.text('[data-folders-notices]'), '부분 실패 안내')
        assert not long[1].exists() and long[2].is_file() and long[0].is_file()
        assert long[1] not in locations(core) and {long[0], long[2]} <= locations(core)
        ui.capture('partial-failure')
        ui.click('[data-folders-notices] button[aria-label="안내 닫기"]')
        checks.append('일부 실패: 옮긴 경로만 빠지고 실패한 경로와 까닭이 안내로 보임')

        finish = threading.Event()
        scan = core.scan
        ui.window.scan(operation=lambda: finish.wait(20) and scan())
        try:
            ui.wait(lambda: '검사 중에는 정리할 수 없습니다' in ui.text('[data-duplicate-group]'), '검사 중 잠금')
            ui.click(ui.button(CLEAN))
            assert ui.count(DIALOG) == 0
            ui.capture('scanning')
        finally:
            finish.set()
            ui.wait(lambda: ui.window.worker is None, '검사 끝')
        checks.append('검사 중에는 정리 단추가 잠기고 까닭이 보임')


def check_many():
    media, trash = Media(), FolderTrash(directory / 'many-trash')
    core, folder = open_core('many', media, trash)
    add_copies(core, '대표', folder / '대표.mkv')
    thumbnail = core.videos()[0].thumbnail.name
    now = datetime.now(timezone.utc).isoformat()
    videos, groups = range(2, 5001), 500
    with sqlite3.connect(core.database) as db:
        db.executemany('INSERT INTO videos (id,fingerprint,title,duration,format,thumbnail,registered_at,width,height,resolution_checked) VALUES (?,?,?,?,?,?,?,1920,1080,1)',
                       [(index, f'demo-{index}', f'영상 {index:04}', 3600, 'matroska,webm', thumbnail, now) for index in videos])
        db.executemany('INSERT INTO locations (path,video_id,size) VALUES (?,?,?)',
                       [(str(folder / f'위치 {copy}/{"긴 폴더 이름 " * (index % 8)}/영상 {index:04}.mkv'), index, index * 1_000_000)
                        for index in videos for copy in range(2 + index % 3 if index < groups + 2 else 1)])
    db.close()
    with App(core) as ui:
        for name, operation in (('그룹 수', core.duplicate_video_count), ('그룹 목록', core.duplicate_groups)):
            started = time.perf_counter()
            result = operation()
            measured[f'{name} ms'] = round((time.perf_counter() - started) * 1000, 1)
            assert (result if isinstance(result, int) else len(result)) == groups
        calls = []
        original = core.duplicate_groups
        ui.js('window.longTasks = []; new PerformanceObserver(list => window.longTasks.push(...list.getEntries().map(entry => Math.round(entry.duration)))).observe({entryTypes: ["longtask"]})')
        core.duplicate_groups = lambda: calls.append(1) or original()
        ui.window.navigate_web_tab('folders')
        ui.settle(500)
        assert not calls, '열지 않은 중복 정리 구역의 목록을 만들었습니다'
        started = time.perf_counter()
        ui.open_duplicates()
        ui.wait(lambda: ui.count(HEADERS) == groups, '그룹 수백 개')
        ui.js('document.body.offsetHeight')
        measured['구역 열기 ms'] = round((time.perf_counter() - started) * 1000, 1)
        measured['긴 작업 ms'] = json.loads(ui.js('JSON.stringify(window.longTasks)'))
        assert len(calls) == 1
        ui.capture('groups-many')
        started = time.perf_counter()
        ui.js(f'document.querySelectorAll("{HEADERS}")[3].click(); document.body.offsetHeight')
        ui.wait(lambda: ui.count('[data-duplicate-location]') > 0, '펼치기')
        measured['펼치기 ms'] = round((time.perf_counter() - started) * 1000, 1)
        ui.wait(lambda: '파일 없음' in ui.text('[data-duplicate-location]'), '없는 파일의 코덱')
        ui.show('[data-duplicate-group]:has([data-duplicate-location])')
        ui.capture('groups-many-open')
        calls.clear()
        ui.window.refresh()
        ui.settle(500)
        measured['라이브러리 갱신 한 번에 목록 읽기'] = len(calls)
        assert len(calls) <= 1
        ui.js(f'document.querySelector("{SECTION}").scrollTop = 1e9')
        ui.capture('groups-many-end')
        checks.append(f'영상 5,000편·그룹 {groups}개: 구역을 열 때만 목록을 한 번 읽음, 가로 넘침 없음')


def count_codec_reads(media):
    probed, read = [], media.read_codecs
    media.read_codecs = lambda path, **options: probed.append(path) or read(path, **options)
    return probed


def delay_ok_replies(ui, milliseconds):
    ui.js(f'''(() => {{ const transport = qt.webChannelTransport; window.undelayed ??= transport.onmessage
      transport.onmessage = message => {{ const {{ type, data }} = JSON.parse(message.data)
        if (type === 10 && /"ok": *true/.test(data)) setTimeout(() => window.undelayed.call(transport, message), {milliseconds})
        else window.undelayed.call(transport, message) }} }})()''')


def restore_replies(ui):
    ui.js('qt.webChannelTransport.onmessage = window.undelayed')


def near_button(text, index=1):
    return f'{NEAR_GROUP}:nth-child({index}) button[aria-label^="{text}"]'


def near_video(video_id):
    return f'[data-near-duplicate-video="{video_id}"]'


def original(ui, video_id):
    return ui.js(f'document.querySelector({json.dumps(near_video(video_id) + " [role=radio]")}).getAttribute("aria-checked")') == 'true'


def dismissed_pairs(core):
    with sqlite3.connect(core.database) as db:
        count, = db.execute('SELECT COUNT(*) FROM dismissed_duplicate_pairs').fetchone()
    db.close()
    return count


def keyboard_to_near(ui):
    ui.key('7', 'Control')
    ui.wait(lambda: ui.host.active_tab == 'folders' and ui.count('[data-tab=duplicates]') == 1, 'Ctrl+7 폴더 관리')
    ui.settle(300)
    ui.tab_to('[data-tab=duplicates]')
    ui.key('Space')
    ui.wait(lambda: '장면 색인 완료된' in ui.text(NEAR), '유사 영상 찾기')
    ui.tab_to(ui.button('다른 화질·유사 영상으로 가기'))
    ui.key('Return')
    ui.wait(lambda: ui.focused(NEAR), '둘째 섹션으로 가기')


def near_dismiss(ui, probed, high, low, shown_codec):
    keyboard_to_near(ui)
    assert ui.count(NEAR_GROUP) == 1 and original(ui, high) and '추천 원본' in ui.text(near_video(high))
    ui.settle(500)
    assert not probed and shown_codec not in ui.text(NEAR), '펼치기 전에 코덱을 읽었습니다'
    ui.tab_to(near_button('코덱 비교'), 2)
    ui.key('Return')
    ui.wait(lambda: all(shown_codec in ui.text(near_video(video_id)) for video_id in (high, low)), '펼친 유사 그룹의 코덱')
    ui.tab_to(near_video(high) + ' [role=radio]', 3)
    ui.key('Down')
    assert original(ui, low) and '고른 원본' in ui.text(near_video(low)) and '추천' in ui.text(near_video(high))
    ui.capture('near-original-changed')
    ui.key('Up')
    assert original(ui, high) and '고른 원본' not in ui.text(NEAR)
    ui.key('Tab', 'Shift')
    assert ui.focused(near_button('원본만 남기기'))
    ui.key('Tab', 'Shift')
    assert ui.focused(near_button('다른 영상임'))
    ui.key('Return')
    ui.wait(lambda: ui.count(NEAR_GROUP) == 0 and ui.count(DISMISSAL) == 1, '무시한 그룹이 사라지고 목록에 보임')
    ui.wait(lambda: ui.focused(DISMISSAL + ' button'), '무시한 뒤 초점')
    assert dismissed_pairs(ui.core) == 1
    ui.capture('near-dismissed')
    checks.append('Ctrl+7 → Tab·Space·Enter로 둘째 섹션 → 코덱 펼치기 → 화살표로 원본 바꾸기 → 무시, 초점은 무시 목록에')


def near_restore(ui):
    if not ui.focused(DISMISSAL + ' button'):
        ui.tab_to(DISMISSAL + ' button', 3)
    ui.key('Return')
    ui.wait(lambda: ui.count(NEAR_GROUP) == 1 and ui.count(DISMISSAL) == 0, '해제한 그룹이 돌아옴')
    ui.wait(lambda: ui.focused(NEAR_GROUP + ' button'), '해제한 뒤 초점')
    assert dismissed_pairs(ui.core) == 0


def check_near():
    media = Media()
    probed = count_codec_reads(media)
    core, folder = open_core('near', media, FolderTrash(directory / 'near-trash'))

    def add(name, vector, size, pixels, *more, duration=5400):
        for path in (folder / f'{name}.mkv', *more):
            media.info[path] = MediaInfo(duration, 'matroska', *pixels)
            add_copies(core, name.ljust(size, '.'), path)
        return index_scenes(core, name, vector) if vector else None

    with App(core) as ui:
        ui.open_duplicates()
        ui.wait(lambda: '장면 색인을 마친 영상이 없습니다' in ui.text(NEAR), '색인 0편')
        assert '장면 색인 완료된 0편 기준' in ui.text(NEAR)
        ui.show(NEAR)
        ui.capture('near-0-indexed')

        add('혼자', (0, 0, 1, 0), 3000, (1920, 1080))
        ui.window.refresh()
        ui.wait(lambda: '유사 중복 후보가 없습니다' in ui.text(NEAR), '후보 0개')
        assert '장면 색인 완료된 1편 기준' in ui.text(NEAR) and '미색인' not in ui.text(NEAR)
        ui.capture('near-0-groups')
        checks.append('빈 상태: 색인한 영상이 없을 때와 후보가 없을 때의 문구가 다르고, 미색인이 0편이면 안내에서 빠짐')

        high = add('여름밤 원본', (1, 0, 0, 0), 9000, (3840, 2160), folder / '보관/여름밤 원본.mkv')
        low = add('여름밤 저화질', (0.99, 0.1, 0, 0), 3000, (1280, 720), duration=5402)
        add('색인 안 함', None, 2000, (1920, 1080))
        ui.window.refresh()
        ui.wait(lambda: ui.count(NEAR_GROUP) == 1, '유사 그룹')
        assert '장면 색인 완료된 3편 기준 (미색인 1편은 색인 후 유사 중복 비교에 포함)' in ui.text(NEAR)
        text = ui.text(near_video(high))
        for part in ('여름밤 원본', '3840×2160', '8.8 KiB', '평균', '1:30:00', '태그 없음', '하이라이트 없음', '자막 없음', '번역 없음', '아직 안 봄', str(folder / '보관/여름밤 원본.mkv')):
            assert part in text, f'{part} 없음: {text}'
        assert '중복 정리 1' in ui.text('[data-tab=duplicates]')
        assert ui.js(f'[...document.querySelectorAll("{NEAR} button")].filter(e => /남기|정리|휴지통|합치|옮기/.test(e.textContent)).map(e => e.closest("{NEAR_GROUP}") !== null).join()') == 'true'
        ui.js(f'document.querySelector("{SECTION}").scrollTop = 0')
        ui.capture('near-few')
        checks.append('두 섹션과 미색인 안내, 영상마다 비교할 정보가 보이고 정리 단추는 그룹마다 하나뿐임')
        ui.click('nav[aria-label="폴더 관리 구역"] [data-tab=folders]')
        near_dismiss(ui, probed, high, low, 'H.264 · AAC')
        near_restore(ui)
        assert '원본을 뺀 용량 2.94 KiB' in ui.text(NEAR_GROUP)
        ui.click(near_video(low) + ' [role=radio]')
        assert '원본을 뺀 용량 17.6 KiB' in ui.text(NEAR_GROUP), '위치가 둘인 영상의 용량을 한 번만 셌습니다'
        assert '8.8 KiB' in ui.text(near_video(high))
        ui.click(near_video(high) + ' [role=radio]')
        checks.append('원본을 뺀 용량은 나머지 영상의 모든 위치를 더하고, 원본을 바꾸면 다시 셈')
        checks.append('무시 해제하면 그룹이 돌아오고 초점이 그 그룹에 있음')

        ui.click(near_button('코덱 비교'))
        assert 'H.264' not in ui.text(NEAR)
        ui.hover(near_button('다른 영상임'))
        ui.capture('near-hover')
        gate = threading.Event()
        path = folder / '여름밤 저화질.mkv'
        media.gate[path], media.codecs[path] = gate, OSError('파일이 손상됐거나 영상이 아닙니다.')
        os.utime(path, (1, 1))
        ui.click(near_button('코덱 비교'))
        ui.wait(lambda: '코덱 읽는 중' in ui.text(near_video(low)), '코덱 읽는 중')
        gate.set()
        ui.wait(lambda: '코덱을 읽지 못함' in ui.text(near_video(low)), '읽지 못한 코덱')
        ui.capture('near-codecs')
        ui.click(HEADERS)
        ui.wait(lambda: ui.count('[data-duplicate-location]') == 2, '복사본 그룹 펼치기')
        assert ui.js(f'document.querySelector({json.dumps(near_button("코덱 비교"))}).getAttribute("aria-expanded")') == 'false'
        checks.append('두 섹션을 통틀어 한 그룹만 펼쳐지고, 코덱은 펼친 동안만 보임')

        third = add('여름밤 ' + '아주 긴 제목이 이어지는 영상 ' * 6, (1, 0, 0.05, 0), 2000, (640, 360),
                    folder / LONG_FOLDER.strip() / LONG_FOLDER.strip() / '여름밤 사본.mkv')
        ui.window.refresh()
        ui.wait(lambda: ui.count('[data-near-duplicate-video]') == 3, '셋인 그룹')
        ui.click(near_video(low) + ' [role=radio]')
        assert original(ui, low)
        ui.show(near_video(third))
        ui.capture('near-long')
        apart = near_video(third) + ' button[aria-label^="이 영상만 다름"]'
        ui.tab_to(apart, 4)
        ui.key('Return')
        ui.wait(lambda: ui.count('[data-near-duplicate-video]') == 2 and ui.count(DISMISSAL) == 1, '영상 하나 떼기')
        ui.wait(lambda: ui.focused(NEAR_GROUP + ' button'), '떼어 낸 뒤 초점')
        assert original(ui, high) and dismissed_pairs(core) == 2
        checks.append('셋인 그룹에서 하나를 키보드로 떼면 남은 둘이 추천 원본으로 돌아가고 초점은 그 그룹에 있음')

        dismiss = core.dismiss_near_duplicates

        def locked(request):
            raise sqlite3.OperationalError('database is locked')
        core.dismiss_near_duplicates = locked
        ui.tab_to(near_button('다른 영상임'), 3)
        ui.key('Return')
        ui.wait(lambda: 'database is locked' in ui.text(NOTICES), '저장 실패 안내')
        assert ui.count(NEAR_GROUP) == 1 and ui.count(DISMISSAL) == 1 and ui.focused(near_button('다른 영상임'))
        ui.capture('near-dismiss-failed')
        core.dismiss_near_duplicates = dismiss
        ui.click(f'{NOTICES} button[aria-label="안내 닫기"]')
        checks.append('무시를 저장하지 못하면 목록과 초점은 그대로이고 까닭이 안내로 보임')

        core.exclude_video(third)
        ui.window.refresh()
        ui.wait(lambda: '제외' in ui.text(DISMISSAL), '제외한 영상 표시')
        ui.show(DISMISSAL)
        ui.capture('near-dismissals')

        find = core.near_duplicates

        def broken(*, cancelled):
            raise sqlite3.OperationalError('장면 색인을 읽지 못했습니다')
        core.near_duplicates = broken
        ui.window.refresh()
        ui.wait(lambda: '유사 영상을 찾지 못했습니다' in ui.text(NEAR), '찾기 실패')
        assert '장면 색인을 읽지 못했습니다' in ui.text(NEAR) and ui.count(HEADERS) == 1 and '장면 색인을' not in ui.text(NOTICES)
        ui.show(NEAR)
        ui.capture('near-failed')
        failures = []
        core.near_duplicates = lambda **options: failures.append(1) or broken(**options)
        delay_ok_replies(ui, 700)
        ui.click(ui.button('다시 시도', NEAR))
        ui.wait(lambda: failures, '응답보다 먼저 온 두 번째 실패')
        ui.settle(1600)
        assert '다시 찾는 중' not in ui.text(NEAR), '끝난 찾기가 진행 중으로 남았습니다'
        assert not ui.js('document.querySelector("[data-check]").ariaDisabled === "true"'), '다시 시도가 잠겼습니다'
        core.near_duplicates = find
        ui.click(ui.button('다시 시도', NEAR))
        ui.wait(lambda: ui.count(NEAR_GROUP) == 1, '다시 시도')
        ui.wait(lambda: ui.focused(NEAR_GROUP + ' button'), '다시 시도한 뒤 초점')
        checks.append('찾기에 실패하면 둘째 섹션에만 까닭과 다시 시도가 보이고, 성공하면 초점이 그룹으로 감. 응답이 실패 신호보다 늦어도 다시 누를 수 있음')

        ui.click(near_button('다른 영상임'))
        ui.wait(lambda: ui.count(DISMISSAL) == 2 and ui.count(NEAR_GROUP) == 0, '응답보다 먼저 온 무시 결과')
        ui.settle(1600)
        assert '다시 찾는 중' not in ui.text(NEAR), '끝난 찾기가 진행 중으로 남았습니다'
        restore_replies(ui)
        ui.click(DISMISSAL + ' button')
        ui.wait(lambda: ui.count(NEAR_GROUP) == 1, '무시 해제')

        searching, resume_search = threading.Event(), threading.Event()

        def held(*, cancelled):
            searching.set()
            resume_search.wait(20)
            return find(cancelled=cancelled)
        core.near_duplicates = held
        core.dismiss_near_duplicates = locked
        ui.window.refresh()
        ui.wait(lambda: searching.is_set() and '다시 찾는 중' in ui.text(NEAR), '따로 도는 찾기')
        ui.click(near_button('다른 영상임'))
        ui.wait(lambda: 'database is locked' in ui.text(NOTICES), '찾는 동안의 저장 실패')
        assert '다시 찾는 중' in ui.text(NEAR), '저장 실패가 따로 도는 찾기의 진행 표시를 껐습니다'
        resume_search.set()
        ui.wait(lambda: '다시 찾는 중' not in ui.text(NEAR), '찾기 끝')
        core.near_duplicates, core.dismiss_near_duplicates = find, dismiss
        ui.click(f'{NOTICES} button[aria-label="안내 닫기"]')
        checks.append('무시 응답이 결과보다 늦어도 진행 표시가 남지 않고, 저장 실패는 따로 도는 찾기의 진행 표시를 끄지 않음')

        entered, cancelled_search = threading.Event(), threading.Event()

        def slow(*, cancelled):
            entered.set()
            while not cancelled():
                time.sleep(0.01)
            cancelled_search.set()
        ui.click('nav[aria-label="폴더 관리 구역"] [data-tab=folders]')
        core.near_duplicates = slow
        ui.click('[data-tab=duplicates]')
        ui.wait(lambda: entered.is_set() and ui.count(HEADERS) == 1 and '유사 영상을 찾는 중…' in ui.text(NEAR), '복사본이 먼저 보임')
        ui.show(NEAR)
        ui.capture('near-searching')
        ui.click('nav[aria-label="폴더 관리 구역"] [data-tab=folders]')
        ui.wait(cancelled_search.is_set, '구역을 닫으면 찾기 취소')
        core.near_duplicates = find
        checks.append('유사 영상을 찾는 동안 복사본이 먼저 보이고, 구역을 닫으면 찾기를 취소함')

        ui.click('[data-tab=duplicates]')
        ui.wait(lambda: ui.count(NEAR_GROUP) == 1 and '장면 색인 완료된 3편 기준 (미색인 1편' in ui.text(NEAR), '색인하기 전')
        media.codecs.clear()
        os.utime(path, (2, 2))
        ui.click(near_video(low) + ' [role=radio]')
        ui.click(near_button('코덱 비교'))
        ui.wait(lambda: all('H.264' in ui.text(near_video(video_id)) for video_id in (high, low)), '색인하기 전에 펼치기')
        ui.tab_to(near_button('다른 영상임'), 2)
        scroll = f'document.querySelector("{SECTION}").scrollTop'
        before, library, copies_read = ui.js(scroll), ui.host.change, []
        copies = core.duplicate_groups
        core.duplicate_groups = lambda: copies_read.append(1) or copies()
        core.request_scene_index([video.id for video in core.videos() if video.title == '색인 안 함'])
        ui.wait(lambda: ui.count(NEAR_GROUP) == 2, '색인이 끝나면 저절로 더해지는 그룹', 5)
        assert '장면 색인 완료된 4편 기준' in ui.text(NEAR) and '미색인' not in ui.text(NEAR)
        ui.settle(500)
        assert ui.js(f'document.querySelector({json.dumps(near_button("코덱 비교"))}).getAttribute("aria-expanded")') == 'true'
        assert original(ui, low) and all('H.264' in ui.text(near_video(video_id)) for video_id in (high, low))
        assert ui.focused(near_button('다른 영상임')) and before > 0 and ui.js(scroll) == before
        assert not copies_read and ui.host.change == library, '복사본이나 다른 화면까지 갱신했습니다'
        core.duplicate_groups = copies
        ui.capture('near-indexed')
        checks.append('구역을 연 채 색인이 끝나면 그룹과 미색인 수가 저절로 바뀌고, 펼친 그룹·고른 원본·초점·스크롤은 그대로이며 복사본은 다시 읽지 않음')


def records_of(core, video_id):
    transcript = core.transcript(video_id)
    return ([tag.name for tag in core.video_tags(video_id)], [highlight.start for highlight in core.highlights(video_id)],
            len(core.viewings(video_id)), len(transcript.lines) if transcript else 0)


def add_highlight(core, video_id, start):
    known = {highlight.id for highlight in core.highlights(video_id)}
    core.switch_to(video_id)
    core.execute_highlight_command(core.command_for_key('Insert'))
    core.playback.end()
    added, = (highlight for highlight in core.highlights(video_id) if highlight.id not in known)
    core.update_highlight(added.id, start=start, end=None, note='')


def press_near_clean(ui):
    ui.show(near_button('원본만 남기기'))
    ui.click(near_button('원본만 남기기'))
    assert ui.focused(near_button('원본만 남기기')) or ui.count(DIALOG), '떠 있는 안내에 가려 단추를 누르지 못했습니다'


def open_near_confirmation(ui):
    press_near_clean(ui)
    ui.wait(lambda: ui.count(DIALOG) == 1 and '휴지통으로 옮길 파일' in ui.text(DIALOG), '유사 정리 확인 창')
    ui.settle(300)


def close_dialog(ui):
    ui.key('Escape')
    ui.wait(lambda: ui.count(DIALOG) == 0, '대화상자 닫힘')


def dismiss_cleanup_notice(ui):
    ui.click(f'{NOTICES} button[aria-label="안내 닫기"]')
    ui.wait(lambda: '유사 영상' not in ui.text(NOTICES), '정리 안내 닫기')


def near_clean(ui, kept, discarded, path):
    core = ui.core
    before = records_of(core, discarded)
    ui.tab_to(near_button('원본만 남기기'), 4)
    ui.key('Return')
    ui.wait(lambda: '휴지통으로 옮길 파일 1개' in ui.text(DIALOG), '유사 정리 확인 창')
    ui.settle(300)
    shown = ui.text(DIALOG)
    assert str(path) in ui.text(f'{DIALOG} [aria-label="휴지통으로 옮길 파일"]')
    for part in ('태그\n1개', '하이라이트\n새로 1개 · 기존에 보강 1개', '시청 기록\n1개', '자막\n없음', '번역\n없음'):
        assert part in shown, f'{part} 없음: {shown}'
    assert '시리즈\n' not in shown
    assert LENGTH_WARNING not in shown
    assert ui.js(f'document.querySelector("{DIALOG}").contains(document.activeElement)'), '초점이 확인 창 밖에 있습니다'
    ui.key('Escape')
    ui.wait(lambda: ui.count(DIALOG) == 0 and ui.focused(near_button('원본만 남기기')), 'Esc 뒤 연 단추로 초점 복귀')
    assert path.is_file() and records_of(core, discarded) == before and not core.excluded_videos()
    ui.key('Return')
    ui.wait(lambda: '휴지통으로 옮길 파일 1개' in ui.text(DIALOG), '유사 정리 확인 창 다시 열기')
    ui.settle(300)
    ui.tab_to(ui.button(NEAR_CONFIRM, DIALOG))
    ui.capture('near-confirm-focus')
    ui.key('Return')
    ui.wait(lambda: '유사 영상 1편을 원본에 합치고 파일 1개를 휴지통으로 옮겼습니다' in ui.text(NOTICES), '유사 정리 결과 안내')
    ui.wait(lambda: ui.count(NEAR_GROUP) == 0 and '유사 중복 후보가 없습니다' in ui.text(NEAR), '정리한 그룹이 사라짐')
    ui.wait(lambda: ui.focused(NEAR), '사라진 그룹의 초점이 섹션으로 옮겨짐')
    assert not path.exists() and path not in locations(core)
    assert records_of(core, kept) == (['강의', '여행'], [2.0, 8.0], 2, 0) and records_of(core, discarded) == before
    assert [video.id for video in core.excluded_videos()] == [discarded] and [video.id for video in core.videos()] == [kept]
    ui.capture('near-cleaned')
    checks.append('유사 정리: Tab·Enter로 확인 창 → Esc(아무것도 바뀌지 않음·초점 복귀) → 실행 → 파일 이동·기록 병합·제외·초점')


def give_records(core, kept, discarded):
    for video_id, tags in ((kept, ['강의']), (discarded, ['강의', '여행'])):
        for tag in tags:
            core.add_video_tag(video_id, tag)
    add_highlight(core, kept, 2.0)
    core.add_highlight_tag(core.highlights(kept)[0].id, '원본')
    add_highlight(core, discarded, 3.0)
    core.add_highlight_tag(core.highlights(discarded)[0].id, '명장면')
    time.sleep(0.01)
    add_highlight(core, discarded, 8.0)
    with sqlite3.connect(core.database) as db:
        db.execute('DELETE FROM viewings WHERE id NOT IN (SELECT MIN(id) FROM viewings GROUP BY video_id)')
    db.close()


def check_near_clean():
    media, trash = Media(), FolderTrash(directory / 'near-clean-trash')
    core, folder = open_core('near-clean', media, trash)
    axes = iter(range(100))

    def group(name, *videos):
        axis, ids = next(axes), []
        for index, (title, duration, *paths) in enumerate(videos):
            vector = np.zeros(32)
            vector[axis], vector[31] = 1, index * 0.05
            for path in paths or (folder / name / f'{title}.mkv',):
                media.info[path] = MediaInfo(duration, 'matroska', 1920 - index * 320, 1080 - index * 180)
                core.add_file(write(path, title.ljust(9000 - index * 1000, '.')))
            video = next(video for video in core.videos() if any(location.path == path for location in video.locations))
            core.rename_video(video.id, title)
            ids.append(index_scenes(core, title, vector))
        return ids

    kept, discarded = group('짝', ('여름밤 원본', 5400), ('여름밤 저화질', 5402))
    give_records(core, kept, discarded)
    with App(core) as ui:
        keyboard_to_near(ui)
        near_clean(ui, kept, discarded, folder / '짝/여름밤 저화질.mkv')
        ui.window.navigate_web_tab('library')
        ui.wait(lambda: '여름밤 저화질' not in ui.text('main') and '여름밤 원본' in ui.text('main'), '라이브러리에서 사라짐')
        ui.open_duplicates()
        dismiss_cleanup_notice(ui)
        checks.append('정리한 영상은 라이브러리에서 바로 사라지고 원본은 남음')

        series_ep1, = group('시리즈1화', ('강좌 1화', 5400))
        series_ep2, = group('시리즈2화', ('강좌 2화', 5400))
        series_kept, series_discarded = group('시리즈짝', ('강좌 3화 원본', 5400), ('강좌 3화 저화질', 5400))
        series_ep4, = group('시리즈4화', ('강좌 4화', 5400))
        course = core.create_series('강좌 묶음', (series_ep1, series_ep2, series_discarded, series_ep4))
        ui.window.refresh()
        ui.wait(lambda: ui.count(NEAR_GROUP) == 1 and ui.count('[data-near-duplicate-video]') == 2, '시리즈 유사 그룹')
        open_near_confirmation(ui)
        shown = ui.text(DIALOG)
        assert '시리즈\n강좌 묶음 (3화 자리)' in shown, f'시리즈 표시 없음: {shown}'
        ui.capture('near-confirm-series')
        ui.click(ui.button(NEAR_CONFIRM, DIALOG))
        ui.wait(lambda: '유사 영상 1편을 원본에 합치고 파일 1개를 휴지통으로 옮겼습니다' in ui.text(NOTICES), '시리즈 유사 정리 완료')
        ui.wait(lambda: ui.count(NEAR_GROUP) == 0, '시리즈 그룹 사라짐')
        inherited = core.series_for_video(series_kept)
        assert inherited is not None and inherited.id == course.id and inherited.video_ids == (series_ep1, series_ep2, series_kept, series_ep4)
        assert core.series_for_video(series_discarded) is None
        dismiss_cleanup_notice(ui)
        checks.append('이어받을 시리즈: 확인 창에 시리즈와 회차 자리가 보이고, 정리 뒤 원본이 그 자리를 이어받음')

        long = ('아주 긴 제목이 이어지는 영상 ' * 6).strip()
        first, *others = group('셋 이상', (f'첫째 {long}', 5400), *(
            (f'{index}번째 {long}', 5403, *(folder / f'{index}' / LONG_FOLDER.strip() / LONG_FOLDER.strip() / f'{copy} 사본.mkv' for copy in range(4)))
            for index in range(2, 6)))
        long_ep1, = group('긴시리즈1화', ('긴 시리즈 1화', 5400))
        long_ep2, = group('긴시리즈2화', ('긴 시리즈 2화', 5400))
        long_series = ('아주 긴 시리즈 이름이 확인 대화상자에서 가로로 넘치지 않고 줄바꿈되는 묶음 ' * 2).strip()
        core.create_series(long_series, (long_ep1, long_ep2, others[0]))
        for index, video_id in enumerate(others):
            core.add_video_tag(video_id, f'태그 {index}')
            add_highlight(core, video_id, 100 * index)
        subtitles = [write(folder / f'{index}' / LONG_FOLDER.strip() / LONG_FOLDER.strip() / f'{copy} 사본.ko.srt', SRT) for index in (2, 3) for copy in range(3)]
        core.scan()
        ui.window.refresh()
        ui.wait(lambda: ui.count(NEAR_GROUP) == 1 and ui.count('[data-near-duplicate-video]') == 5, '다섯인 그룹')
        ui.show(NEAR_GROUP)
        ui.capture('near-clean-group')
        open_near_confirmation(ui)
        text = ui.text(DIALOG)
        for part in ('휴지통으로 옮길 파일 16개', '태그\n4개', '새로 4개', f'시리즈\n{long_series} (3화 자리)', LENGTH_WARNING, '외부 자막 연결이 끊깁니다', subtitles[0].name):
            assert part in text, f'{part} 없음: {text}'
        assert ui.js(f'(e => e.scrollWidth <= e.clientWidth)(document.querySelector("{DIALOG}"))'), '확인 대화상자가 가로로 넘칩니다'
        assert ui.js(f'(e => e.scrollWidth <= e.clientWidth)(document.querySelector("{DIALOG} dl"))'), '합칠 기록 목록이 가로로 넘칩니다'
        ui.capture('near-confirm-long')
        ui.js(f'[...document.querySelectorAll("{DIALOG} *")].filter(e => e.scrollHeight > e.clientHeight + 1 && !e.matches("ul")).forEach(e => e.scrollTop = 1e9)')
        ui.capture('near-confirm-long-end')
        assert ui.js(f'(r => r.top >= 0 && r.bottom <= innerHeight)(document.querySelector("{DIALOG}").getBoundingClientRect())')
        checks.append('영상 다섯·긴 제목과 경로·길이 차이 2초 초과·끊길 자막 여섯이 확인 창 안에서 스크롤로 모두 보임')

        core.add_video_tag(others[0], '확인하는 동안')
        ui.window.refresh()
        ui.wait(lambda: '확인하는 동안 이 그룹이 바뀌었습니다' in ui.text(DIALOG), '바뀐 그룹 안내')
        ui.js(f'document.querySelector({json.dumps(ui.button(NEAR_CONFIRM, DIALOG))}).focus()')
        ui.key('Return')
        assert ui.count(DIALOG) == 1 and ui.window.worker is None and {video.id for video in core.excluded_videos()} == {discarded, series_discarded}
        ui.capture('near-confirm-outdated')
        close_dialog(ui)
        checks.append('확인 창이 열린 동안 그룹이 바뀌면 실행할 수 없음')

        preview = core.preview_near_duplicate_cleanup
        ready = threading.Event()
        core.preview_near_duplicate_cleanup = lambda choice: ready.wait(20) and preview(choice)
        press_near_clean(ui)
        ui.wait(lambda: '정리할 내용을 확인하는 중' in ui.text(DIALOG), '미리보기를 기다림')
        ui.js(f'document.querySelector({json.dumps(ui.button(NEAR_CONFIRM, DIALOG))}).focus()')
        ui.key('Return')
        assert ui.count(DIALOG) == 1 and ui.window.worker is None
        ui.capture('near-confirm-loading')
        ready.set()
        ui.wait(lambda: '휴지통으로 옮길 파일 16개' in ui.text(DIALOG), '늦게 온 미리보기')
        close_dialog(ui)

        def locked(choice):
            raise sqlite3.OperationalError('database is locked')
        core.preview_near_duplicate_cleanup = locked
        press_near_clean(ui)
        ui.wait(lambda: 'database is locked' in ui.text(DIALOG), '미리보기 실패')
        ui.capture('near-confirm-failed')
        close_dialog(ui)
        core.preview_near_duplicate_cleanup = preview
        checks.append('미리보기가 늦거나 실패하면 까닭이 보이고 확인 단추는 실행되지 않음')

        stuck = folder / '2' / LONG_FOLDER.strip() / LONG_FOLDER.strip() / '1 사본.mkv'
        trash.refused = {stuck: '휴지통으로 옮기지 못했습니다. 다른 프로그램이 파일을 쓰고 있거나 휴지통이 없는 드라이브인지 확인하세요.'}
        unrecorded = stuck.with_name('0 사본.mkv')
        trash.moving = lambda path: '4' in path.relative_to(folder).parts and core.add_video_tag(others[2], '옮기는 동안')
        with sqlite3.connect(core.database) as db:
            db.execute(f"CREATE TRIGGER unrecorded BEFORE DELETE ON locations WHEN OLD.path = '{unrecorded}' BEGIN SELECT RAISE(ABORT, '디스크 오류'); END")
            db.execute(f"CREATE TRIGGER broken BEFORE UPDATE OF excluded ON videos WHEN NEW.id = {others[1]} BEGIN SELECT RAISE(ABORT, '디스크 오류'); END")
        db.close()
        open_near_confirmation(ui)
        trash.gate = threading.Event()
        ui.click(ui.button(NEAR_CONFIRM, DIALOG))
        ui.wait(lambda: '중복 정리 중입니다' in ui.text(NEAR_GROUP), '정리 중 잠금')
        ui.capture('near-cleaning')
        trash.gate.set()
        ui.wait(lambda: '2편은 합치지 않았습니다' in ui.text(NOTICES), '부분 실패 안내')
        text = ui.text(NOTICES)
        for part in ('유사 영상 2편을 원본에 합치고 파일 15개를', '남은 파일부터 이어서', str(stuck), '다른 프로그램이 파일을 쓰고', '디스크 오류', '휴지통에서 파일을 되돌리고',
                     '1편은 확인한 것과 다르게 합쳤습니다', '바뀐 것: 태그', '옮기지 못한 파일 1개', '기록하지 못한 파일 1개 · 다시 검사하면'):
            assert part in text, f'{part} 없음: {text}'
        assert str(unrecorded) not in ui.text(f'{NOTICES} [aria-label^="옮기지 못한 파일"]')
        assert stuck.is_file() and {video.id for video in core.excluded_videos()} == {discarded, series_discarded, *others[2:]}
        ui.wait(lambda: ui.count('[data-near-duplicate-video]') == 2, '남은 그룹')
        ui.capture('near-partial-failure')
        ui.js('document.querySelector("[data-folders-notices]").scrollTop = 1e9')
        ui.js('[...document.querySelectorAll("[data-folders-notices] *")].forEach(e => e.scrollTop = 1e9)')
        ui.capture('near-partial-failure-end')
        dismiss_cleanup_notice(ui)
        checks.append('부분 실패: 옮긴 경로·실패한 경로와 까닭·병합 저장 실패·기록하지 못한 파일·확인과 달라진 병합·이어 가는 방법이 영상마다 보이고, 끝난 영상은 합쳐진 채 남음')

        trash.refused, trash.gate, trash.moving = {}, None, lambda path: None
        finish, scan = threading.Event(), core.scan
        ui.window.scan(operation=lambda: finish.wait(20) and scan())
        try:
            ui.wait(lambda: '검사 중에는 정리할 수 없습니다' in ui.text(NEAR_GROUP), '검사 중 잠금')
            press_near_clean(ui)
            assert ui.count(DIALOG) == 0
            ui.capture('near-scanning')
        finally:
            finish.set()
            ui.wait(lambda: ui.window.worker is None, '검사 끝')
        checks.append('검사 중에는 유사 정리 단추가 잠기고 까닭이 보임')

        ui.wait(lambda: '검사 중에는' not in ui.text(NEAR_GROUP), '잠금 풀림')
        core.playback.start(first, 0)
        open_near_confirmation(ui)
        ui.click(ui.button(NEAR_CONFIRM, DIALOG))
        ui.wait(lambda: '유사 영상을 정리하지 않았습니다: 재생 중인 영상입니다' in ui.text(NOTICES), '재생 중 거절')
        core.playback.end()
        assert stuck.is_file()
        ui.capture('near-refused')
        dismiss_cleanup_notice(ui)
        checks.append('재생 중이면 아무것도 옮기지 않고 까닭이 안내로 보임')
        ui.click('nav[aria-label="폴더 관리 구역"] [data-tab=excluded]')
        ui.capture('excluded')


def check_near_many():
    core, folder = open_core('near-many', Media(), FolderTrash(directory / 'near-many-trash'))
    add_copies(core, '대표', folder / '대표.mkv')
    thumbnail = core.videos()[0].thumbnail.name
    now = datetime.now(timezone.utc).isoformat()
    videos, groups, largest = 5000, 500, 12

    def vector_of(index):
        if index < groups * 2:
            return vectors[index // 2]
        in_largest_group = index < groups * 2 + largest - 2
        return vectors[0 if in_largest_group else index]

    vectors = np.random.default_rng(610).standard_normal((videos, 512)).astype(np.float32)
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    with sqlite3.connect(core.database) as db:
        db.executemany('INSERT INTO videos (id,fingerprint,title,duration,format,thumbnail,registered_at,width,height,resolution_checked) VALUES (?,?,?,?,?,?,?,?,?,1)',
                       [(index + 2, f'demo-{index}', f'영상 {index:04}', 3600, 'matroska,webm', thumbnail, now, 1920 - index % 2 * 640, 1080 - index % 2 * 360) for index in range(videos)])
        db.executemany('INSERT INTO locations (path,video_id,size) VALUES (?,?,?)',
                       [(str(folder / f'위치/{"긴 폴더 이름 " * (index % 8)}/영상 {index:04}.mkv'), index + 2, (index + 1) * 1_000_000) for index in range(videos)])
    db.close()
    store = core._scenes.store()
    for index in range(videos):
        store.append(f'demo-{index}', [0.0], [vector_of(index)], 2.0)
        assert store.finish(f'demo-{index}', 2.0)
    calls, find = [], core.near_duplicates

    def counted(**options):
        started = time.perf_counter()
        result = find(**options)
        calls.append(round((time.perf_counter() - started) * 1000, 1))
        return result
    core.near_duplicates = counted
    with App(core) as ui:
        ui.js('window.longTasks = []; new PerformanceObserver(list => window.longTasks.push(...list.getEntries().map(entry => Math.round(entry.duration)))).observe({entryTypes: ["longtask"]})')
        ui.window.navigate_web_tab('folders')
        ui.settle(500)
        assert not calls, '열지 않은 중복 정리 구역에서 유사 영상을 찾았습니다'
        started = time.perf_counter()
        ui.open_duplicates()
        ui.wait(lambda: ui.count(NEAR_GROUP) == groups, '유사 그룹 수백 개')
        ui.js('document.body.offsetHeight')
        measured['유사 구역 열기 ms'] = round((time.perf_counter() - started) * 1000, 1)
        measured['긴 작업 ms'] = json.loads(ui.js('JSON.stringify(window.longTasks)'))
        ui.settle(500)
        measured['구역에 들어올 때 찾기'] = calls.copy()
        assert len(calls) == 1
        biggest = f'{NEAR_GROUP}:has([data-near-duplicate-video]:nth-child({largest}))'
        assert ui.count(biggest) == 1
        ui.show(biggest)
        ui.capture('near-many')
        ui.js(f'document.querySelector({json.dumps(biggest + " button")}).click()')
        ui.js(f'document.querySelectorAll({json.dumps(biggest + " [role=radio]")})[2].click()')
        ui.wait(lambda: '파일 없음' in ui.text(biggest) and '고른 원본' in ui.text(biggest), '큰 그룹 펼치고 원본 바꾸기')
        ui.js('window.longTasks = []')
        finish = threading.Event()
        ui.window.scan(operation=lambda: finish.wait(20) and core.scan(folders=(folder / '없음',)))
        locked = f'document.querySelectorAll("{NEAR_GROUP} button[aria-disabled=true]").length === {groups}'
        ui.wait(lambda: ui.js(locked), '검사 중 잠금')
        ui.settle(300)
        measured['검사 중 잠금의 긴 작업 ms'] = json.loads(ui.js('JSON.stringify(window.longTasks)'))
        finish.set()
        ui.wait(lambda: ui.window.worker is None, '검사 끝')
        ui.wait(lambda: not ui.js(locked) and len(calls) == 2, '검사 뒤 찾기')
        calls.pop()
        ui.window.navigate_web_tab('library')
        ui.window.navigate_web_tab('folders')
        ui.settle(500)
        assert len(calls) == 1, '펼치기·원본 바꾸기·탭 왕복으로 다시 찾았습니다'
        ui.window.refresh()
        ui.wait(lambda: len(calls) == 2, '라이브러리 갱신 뒤 찾기')
        ui.settle(500)
        assert len(calls) == 2
        ui.window.navigate_web_tab('library')
        ui.window.refresh()
        ui.settle(800)
        assert len(calls) == 2, '보지 않는 동안 찾았습니다'
        ui.window.navigate_web_tab('folders')
        ui.wait(lambda: len(calls) == 3, '바뀐 라이브러리로 돌아온 뒤 찾기')
        ui.settle(500)
        assert len(calls) == 3
        ui.window.refresh()
        ui.window.navigate_web_tab('library')
        ui.settle(1000)
        assert len(calls) == 3, '갱신 직후 떠난 탭에서 찾았습니다'
        ui.window.navigate_web_tab('folders')
        ui.wait(lambda: len(calls) == 4, '갱신 직후 떠났다 돌아온 뒤 찾기')
        ui.settle(1000)
        measured['찾기마다 걸린 ms'] = calls
        assert len(calls) == 4
        ui.js(f'document.querySelector("{SECTION}").scrollTop = 1e9')
        ui.capture('near-many-end')
        checks.append(f'영상 {videos:,}편·유사 그룹 {groups}개: 구역을 열 때와 라이브러리가 바뀔 때만 한 번씩 찾고, 갱신 직후 떠나도 보지 않는 동안은 찾지 않음')


def forget_recycled(original, recycled):
    """이 검사가 휴지통에 넣은 항목 하나($R 내용과 짝인 $I 기록)만 지운다."""
    record = recycled.with_name('$I' + recycled.name.removeprefix('$R'))
    assert recycled.name.startswith('$R') and '$Recycle.Bin'.casefold() in str(recycled).casefold(), recycled
    assert str(original).encode('utf-16-le') in record.read_bytes(), f'다른 항목의 기록입니다: {record}'
    recycled.unlink()
    record.unlink()


def check_real():
    trash = RealTrash()
    media = FFmpegMediaReader()
    core, folder = open_core('real', media, trash)
    moved, kept = folder / 'a.mp4', folder / '보관/사본.mp4'
    kept.parent.mkdir()
    subprocess.run([media.ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=640x360:r=24:d=8', '-f', 'lavfi', '-i', 'sine=d=8',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-y', str(moved)], check=True)
    shutil.copy2(moved, kept)
    content = moved.read_bytes()
    for path in (moved, kept):
        core.add_file(path)
    try:
        with App(core) as ui:
            ui.real_input.bring_to_front(int(ui.window.winId()), lambda reached: ui.wait(reached, '앱 창을 앞으로 가져옴', timeout=5))
            keyboard(ui, kept, moved, 'H.264 · AAC')
            (original, recycled), = trash.moved
            assert original == moved and recycled and recycled.read_bytes() == content
            print(f'휴지통 안 경로: {recycled}', flush=True)
        checks.append('실제 휴지통: 원래 자리에서 사라지고 같은 내용이 휴지통 안 경로에 있음')
    finally:
        for original, recycled in trash.moved:
            if recycled and recycled.exists():
                forget_recycled(original, recycled)
    assert not any(recycled.exists() for _, recycled in trash.moved)
    checks.append('휴지통에서 이 검사가 넣은 항목만 정리')


def check_real_near():
    media = FFmpegMediaReader()
    probed = count_codec_reads(media)
    core, folder = open_core('real-near', media, RealTrash())
    ids, paths = [], []
    for name, pixels, vector in (('원본 화질', '640x360', (1, 0)), ('낮은 화질', '320x180', (0.99, 0.1))):
        path = folder / f'{name}.mp4'
        subprocess.run([media.ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', f'testsrc2=s={pixels}:r=24:d=12', '-f', 'lavfi', '-i', 'sine=d=12',
                        '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-y', str(path)], check=True)
        core.add_file(path)
        ids.append(index_scenes(core, name, vector))
        paths.append(path)
    give_records(core, *ids)

    def front(ui):
        ui.real_input.bring_to_front(int(ui.window.winId()), lambda reached: ui.wait(reached, '앱 창을 앞으로 가져옴', timeout=5))
    with App(core) as ui:
        front(ui)
        near_dismiss(ui, probed, *ids, 'H.264 · AAC')
    trash, content = RealTrash(), paths[1].read_bytes()
    core, _ = open_core('real-near', media, trash)
    try:
        with App(core) as ui:
            front(ui)
            keyboard_to_near(ui)
            assert ui.count(NEAR_GROUP) == 0 and ui.count(DISMISSAL) == 1
            near_restore(ui)
            assert original(ui, ids[0])
            checks.append('실제 창: 무시한 그룹은 앱을 다시 켜도 빠져 있고, 해제하면 돌아옴')
            near_clean(ui, *ids, paths[1])
            (moved, recycled), = trash.moved
            assert moved == paths[1] and recycled and recycled.read_bytes() == content and paths[0].is_file()
            print(f'휴지통 안 경로(유사 영상): {recycled}', flush=True)
        checks.append('실제 휴지통: 유사 정리한 파일이 원래 자리에서 사라지고 같은 내용이 휴지통 안 경로에 있음')
    finally:
        for moved, recycled in trash.moved:
            if recycled and recycled.exists():
                forget_recycled(moved, recycled)
    assert not any(recycled.exists() for _, recycled in trash.moved)
    checks.append('휴지통에서 유사 정리 검사가 넣은 항목만 정리')


try:
    if args.real:
        check_real()
        check_real_near()
    else:
        {'keyboard': check_keyboard_offscreen, 'screens': check_screens, 'many': check_many, 'near': check_near, 'near-clean': check_near_clean, 'near-many': check_near_many}[args.part]()
    print(json.dumps({'mode': 'windows' if args.real else f'offscreen {args.part}', 'checks': checks, 'measured': measured}, ensure_ascii=False, indent=2), flush=True)
finally:
    shutil.rmtree(directory, ignore_errors=True)
