"""통계의 복사본 지표에서 중복 정리까지, 실제 웹 화면과 키보드로 검사한다.

화면: python scripts/check_web_duplicates.py --offscreen --output .local/screens-609
실창: python scripts/check_web_duplicates.py --real
영상·데이터베이스는 OS 임시 폴더에 만든다. 실창은 만든 파일 하나를 실제 휴지통으로 옮겨 확인하고 그 항목만 지운다.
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
parser.add_argument('--output', type=Path, default=ROOT / '.local/screens-609')
PARTS = 'keyboard', 'screens', 'many'
parser.add_argument('--part', choices=PARTS, help='offscreen 검사 가운데 하나만. 없으면 셋을 동시에 돌린다')
args = parser.parse_args()
if args.offscreen and not args.part:
    runs = [subprocess.Popen([sys.executable, __file__, *sys.argv[1:], '--part', part]) for part in PARTS]
    sys.exit(max(abs(run.wait()) for run in runs))
os.environ['QT_QPA_PLATFORM'] = 'offscreen' if args.offscreen else 'windows'
if args.offscreen:
    os.environ['QTWEBENGINE_CHROMIUM_FLAGS'] = '--disable-gpu'
if not shutil.which('ffprobe'):
    os.environ['PATH'] = str(ROOT / '.runtime/ffmpeg') + os.pathsep + os.environ['PATH']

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
CLEAN = '휴지통으로 옮기기…'
METRIC = 'main[aria-label=통계] dd button'
VK = {'Tab': 0x09, 'Return': 0x0D, 'Shift': 0x10, 'Control': 0x11, 'Escape': 0x1B, 'Space': 0x20, '6': 0x36}


class Media:
    def __init__(self):
        self.gate, self.codecs = {}, {}

    def read(self, path):
        return MediaInfo(5400, 'matroska', 1920, 1080)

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


class FolderTrash:
    def __init__(self, folder):
        self.folder, self.refused, self.gate = folder, {}, None
        folder.mkdir()

    def prepare(self, path):
        def move():
            if self.gate:
                self.gate.wait(10)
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
            QTest.qWait(20)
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
            finally:
                for vk in (VK[name], *reversed(held)):
                    self.real_input.key(vk, up=True)
        else:
            flags = Qt.KeyboardModifier.NoModifier
            for modifier in modifiers:
                flags |= getattr(Qt.KeyboardModifier, f'{modifier}Modifier')
            QTest.keyClick(QApplication.focusWidget(), getattr(Qt.Key, f'Key_{name}'), flags)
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
    folder.mkdir()
    core = AppCore(media=media, clock=lambda: datetime.now(timezone.utc), database=folder / 'library.sqlite3', trash=trash)
    core.set_minimum_duration(0)
    return core, folder


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode())
    return path


def add_copies(core, content, *paths):
    for path in paths:
        core.add_file(write(path, content))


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


try:
    if args.real:
        check_real()
    else:
        {'keyboard': check_keyboard_offscreen, 'screens': check_screens, 'many': check_many}[args.part]()
    print(json.dumps({'mode': 'windows' if args.real else f'offscreen {args.part}', 'checks': checks, 'measured': measured}, ensure_ascii=False, indent=2), flush=True)
finally:
    shutil.rmtree(directory, ignore_errors=True)
