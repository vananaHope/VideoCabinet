"""설치된 앱을 실제 창에서 마우스·키보드로 조작해 업데이트, 태그 제안, 재생, 완전 종료를 확인한다(Windows 전용).

    python scripts/check_installed_app.py upgrade --app <설치 폴더> --old-setup <지난 설치 파일> --old-source <지난 버전 소스> --setup <새 설치 파일>
    python scripts/check_installed_app.py scenarios --app <설치 폴더> --setup <설치 파일>
    python scripts/check_installed_app.py quits --app <설치 폴더> --seconds 600 --workers 4

앱 프로세스를 밖에서 다룬다. 조작은 Windows 마우스·키 입력이고, 화면 읽기는 `drive_app.Web`(CDP), 저장 확인은 끝난 뒤의 DB다.
`upgrade`와 `scenarios`는 **기본 데이터 폴더(~/.my-video-manager)를 새로 만든다.** 이미 있으면 시작하지 않으므로 일회용 러너에서만 돌린다.
`upgrade`는 지난 버전을 설치해 쓰다가 새 버전으로 덮어 설치하고, 지난 버전에서 만든 것이 모두 남는지 본다. 끝나면 데이터 폴더를 옆으로 치운다.
`quits`는 임시 데이터로 앱 여러 개를 함께 켰다 끄기를 되풀이해 종료 코드를 센다.
"""
import argparse
import base64
import ctypes
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from contextlib import ExitStack
from ctypes import wintypes
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import drive_app
from drive_app import VIDEOS, Web, pick, until
from measure_playback import playback_times, summary

logger = logging.getLogger(__name__)

if sys.platform == 'win32':
    user32, kernel32, shell32 = (ctypes.WinDLL(name, use_last_error=True) for name in ('user32', 'kernel32', 'shell32'))
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, *[ctypes.c_int] * 4, wintypes.UINT]
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.GetForegroundWindow.restype = wintypes.HWND
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
KEYS = {'Return': 0x0D, 'Escape': 0x1B, 'Tab': 0x09, 'space': 0x20, 'Up': 0x26,
        'Right': 0x27, 'Insert': 0x2D, 'ctrl': 0x11, 'shift': 0x10}
EXTENDED = {'Up', 'Right', 'Insert'}


# ── Windows 입력과 창 ──────────────────────────────────────────────────────────────────────────────────────

class KeyInput(ctypes.Structure):
    _fields_ = [('wVk', wintypes.WORD), ('wScan', wintypes.WORD), ('dwFlags', wintypes.DWORD), ('time', wintypes.DWORD),
                ('dwExtraInfo', ctypes.c_size_t), ('padding', ctypes.c_byte * 8)]


class Input(ctypes.Structure):
    _fields_ = [('type', wintypes.DWORD), ('ki', KeyInput)]


def send(code=0, character=0, up=False, extended=False):
    flags = (4 if character else 0) | (2 if up else 0) | (1 if extended else 0)
    item = Input(1, KeyInput(code, character or user32.MapVirtualKeyW(code, 0), flags))
    assert user32.SendInput(1, ctypes.byref(item), ctypes.sizeof(Input)) == 1, ctypes.get_last_error()


def key(*names):
    for name in names:
        parts = name.split('+')
        codes = [(KEYS.get(part) or ord(part.upper()), part in EXTENDED) for part in parts]
        for code, extended in codes:
            send(code, extended=extended)
        for code, extended in reversed(codes):
            send(code, up=True, extended=extended)
        time.sleep(0.12)


def write(text):
    for letter in text:
        send(character=ord(letter))
        send(character=ord(letter), up=True)
        time.sleep(0.04)


def press(x, y, double=False):
    user32.SetCursorPos(round(x), round(y))
    time.sleep(0.08)
    for _ in range(2 if double else 1):
        user32.mouse_event(2, 0, 0, 0, 0)
        time.sleep(0.03)
        user32.mouse_event(4, 0, 0, 0, 0)
        time.sleep(0.05)


def windows(pid):
    """그 프로세스의 최상위 창 (핸들, 클래스, 제목, 보임)."""
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(handle, _):
        owner, kind, title = wintypes.DWORD(), ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
        user32.GetWindowThreadProcessId(handle, ctypes.byref(owner))
        if owner.value == pid:
            user32.GetClassNameW(handle, kind, 256)
            user32.GetWindowTextW(handle, title, 256)
            found.append((handle, kind.value, title.value, bool(user32.IsWindowVisible(handle))))
        return True
    user32.EnumWindows(each, 0)
    return found


# ── 앱 하나 ───────────────────────────────────────────────────────────────────────────────────────────────

class App:
    """설치된 앱 프로세스 하나. `drive_app.Web`·`pick`이 쓰는 모양(need, owned, state, out)을 갖춘다."""

    cleanup = None

    def __init__(self, folder, data=None):
        self.exe, self.data, self.web, self.process = Path(folder) / 'my-video-manager.exe', data, None, None
        self.name, self.out, self.state = 'installed', drive_app.ROOT / '.local/installed', {'pids': {}, 'port': 0}

    def need(self):
        return self.state

    def owned(self, pid):
        return self.process.poll() is None

    def start(self, cards=None, watch=True):
        self.state['port'] = drive_app.free_port()
        environment = dict(os.environ)
        if watch:
            environment.update(QTWEBENGINE_REMOTE_DEBUGGING=f'127.0.0.1:{self.state["port"]}',
                               QTWEBENGINE_CHROMIUM_FLAGS='--remote-allow-origins=*')
        self.process = subprocess.Popen([str(self.exe), *(['--data-dir', str(self.data)] if self.data else [])], env=environment)
        if self.cleanup is not None:
            self.cleanup.callback(stop_if_running, self.process)
        self.state['pids']['app'] = self.process.pid
        if watch:
            if cards is None:
                cards = len(VIDEOS)
            until(lambda: drive_app.page_address(self), '앱의 웹 화면', 90)
            self.web = Web(self)
            until(lambda: self.web.js('document.querySelectorAll("[id^=video-]").length') >= cards, f'영상 {cards}개 카드', 60)
        else:
            until(self.window, '주 창', 90)
        return self

    def window(self):
        return next((handle for handle, _, title, shown in windows(self.process.pid) if shown and title == 'VideoCabinet'), None)

    def front(self):
        """다른 창이 앞에 있으면 Windows가 활성화를 막는다. 사용자처럼 제목 줄을 눌러 앞으로 가져온다."""
        handle = until(self.window, '보이는 주 창', 15)
        if user32.GetForegroundWindow() != handle:
            left, top, *_ = self.frame()
            press(left + 200, top + 12)
            until(lambda: user32.GetForegroundWindow() == handle, '주 창 활성화', 5)
        return handle

    def frame(self):
        rect = wintypes.RECT()
        user32.GetWindowRect(self.window(), ctypes.byref(rect))
        return rect.left, rect.top, rect.right, rect.bottom

    def click(self, name, role=None, double=False):
        self.front()
        until(lambda: any(name in node[1] and role in (None, node[0]) for node in self.web.nodes()), f'{name} 나타남', 20)
        point = wintypes.POINT(0, 0)
        user32.ClientToScreen(self.window(), ctypes.byref(point))
        x, y = pick(self.web, name, role)
        press(point.x + x, point.y + y, double)
        time.sleep(0.25)

    def wait(self, text, seconds=20, gone=False):
        until(lambda: (text in self.web.text()) != gone, f"'{text}'" + (' 사라짐' if gone else ''), seconds)

    def wait_js(self, code, seconds=20):
        until(lambda: self.web.js(code), code, seconds)

    def ended(self, seconds=40):
        started = time.monotonic()
        try:
            code = self.process.wait(seconds)
        except subprocess.TimeoutExpired:
            pid = self.process.pid
            found = windows(pid)
            main = next(('보임' if shown else '숨김' for _, _, title, shown in found if title == 'VideoCabinet'), '없음')
            popups = sum(shown and 'QWindowPopup' in kind for _, kind, _, shown in found)
            tray = any('TrayIconMessageWindow' in kind for _, kind, *_ in found)
            raise AssertionError(f'{seconds}초 안에 끝나지 않음 (PID {pid}, 주 창 {main}, 팝업 {popups}, 트레이 창 {tray})') from None
        return code, round(time.monotonic() - started, 2)

    def quit_from_settings(self):
        self.front()
        key('ctrl+8')
        self.click('일반', 'button')
        self.click('완전 종료', 'button')
        self.wait('앱을 완전히 종료할까요?')
        self.click('완전 종료', 'button')

    def tray_menu(self, seconds=10):
        """트레이 아이콘을 우클릭했을 때 Windows가 보내는 알림을 보내 메뉴를 열고, 메뉴 창을 돌려준다."""
        def popups():
            return {handle for handle, kind, _, shown in windows(self.process.pid)
                    if shown and 'QWindowPopup' in kind}

        icon = next((handle for handle, kind, *_ in windows(self.process.pid) if 'TrayIconMessageWindow' in kind), None)
        if icon is None:
            raise AssertionError('앱의 트레이 아이콘이 없습니다.')
        x, y = 1500, 800
        user32.SetCursorPos(x, y)
        before = popups()
        user32.PostMessageW(icon, 0x8000 + 101, y << 16 | x, 0x007B)
        opened = until(lambda: popups() - before, '트레이 메뉴', seconds)
        time.sleep(0.4)
        # 다른 작업자가 창을 띄우면 메뉴가 사라진다. 사라진 창이나 시작 덮개에
        # 종료 키를 보내고 프로세스를 기다리지 않도록 같은 팝업이 남았는지 확인한다.
        current = opened & popups()
        if len(current) != 1:
            raise AssertionError('키를 누르기 전에 트레이 메뉴가 닫혔거나 바뀌었습니다.')
        return current.pop()

    def quit_from_tray(self, name):
        """트레이 메뉴의 맨 아래 항목 '완전 종료'를 키로 고른다."""
        self.tray_menu()
        key('Up')
        shot(name)
        key('Return')


def installed_processes(folder):
    command = ('[Console]::OutputEncoding = [Text.Encoding]::UTF8; '
               'Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object { $_.ExecutablePath -and '
               '$_.ExecutablePath.StartsWith($env:MVM_CHECK_DIR, [StringComparison]::OrdinalIgnoreCase) } | '
               'ForEach-Object { "$($_.ProcessId) $($_.ExecutablePath)" }')
    result = subprocess.run(['powershell', '-NoProfile', '-Command', command], capture_output=True, encoding='utf-8',
                            env=dict(os.environ, MVM_CHECK_DIR=str(Path(folder).resolve()) + os.sep), check=True, timeout=15)
    return {int(pid): Path(path) for pid, path in (line.split(' ', 1) for line in result.stdout.splitlines())}


# ── 증거 ─────────────────────────────────────────────────────────────────────────────────────────────────

RESULTS, SHOTS = [], []


def shot(name, app=None):
    """데스크톱을 찍는다. app을 주면 그 창 자리만 남긴다."""
    from PySide6.QtGui import QGuiApplication
    image = QGuiApplication.primaryScreen().grabWindow(0).toImage()
    if app is not None and app.window():
        left, top, right, bottom = app.frame()
        image = image.copy(left, top, right - left, bottom - top)
    path = drive_app.ROOT / '.local/installed' / f'{len(SHOTS):02d}-{name}.jpg'
    assert image.save(str(path), 'JPEG', 82)
    SHOTS.append(path)


def check(label, passed, detail=''):
    RESULTS.append((bool(passed), label, detail))
    print(f'{"PASS" if passed else "FAIL"} {label}' + (f' | {detail}' if detail != '' else ''), flush=True)


def rows(data, query):
    with sqlite3.connect(f'file:{Path(data).as_posix()}/library.sqlite3?mode=ro', uri=True) as db:
        return db.execute(query).fetchall()


def closed_well(app, label, folder):
    """끝난 앱의 종료 코드, 남은 프로세스, DB 상태를 본다."""
    code, seconds = app.ended()
    check(f'{label}: 종료 코드 0', code == 0, f'코드 {code:#x}, {seconds}초')
    time.sleep(1.5)
    left = installed_processes(folder)
    check(f'{label}: 설치 폴더에서 띄운 프로세스가 남지 않음', not left,
          ', '.join(f'{path.name} (PID {pid})' for pid, path in left.items()))
    data = app.data or Path.home() / '.my-video-manager'
    wal = [path.name for path in Path(data).glob('library.sqlite3-*')]
    check(f'{label}: WAL 파일이 남지 않고 DB가 온전함', not wal and rows(data, 'PRAGMA integrity_check') == [('ok',)], ' '.join(wal))


def stop_if_running(process):
    if process.poll() is None:
        print(f'검사에서 시작한 PID {process.pid} 정리', flush=True)
        process.kill()
        process.wait(timeout=10)


def scenario(action):
    def run(*arguments):
        print(f'\n== {action.__doc__}', flush=True)
        # 실패 화면을 남긴 뒤 이 시나리오가 연 프로세스만 핸들로 정리한다.
        # 종료를 확인할 수 없으면 같은 DB와 설치 폴더를 쓰는 다음 검사로 넘어가지 않는다.
        with ExitStack() as cleanup:
            App.cleanup = cleanup
            try:
                action(*arguments)
            except (Exception, SystemExit) as error:
                logger.exception('설치본 검사 실패 | %s', action.__name__)
                check(f'{action.__doc__}: 끝까지 진행', False, repr(error))
                shot(f'failed-{action.__name__}')
            finally:
                App.cleanup = None
    return run


def make_videos(folder):
    for index, (directory, name, seconds, _) in enumerate(VIDEOS):
        path = folder / directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=10', '-f', 'lavfi', '-i',
                        f'sine=frequency={300 + index * 60}', '-t', str(seconds), '-vf', f'hue=h={index * 60}', '-c:v', 'libx264',
                        '-preset', 'ultrafast', '-g', '10', '-c:a', 'aac', '-y', str(path)], check=True)


# ── 태그 제안·되돌리기 ─────────────────────────────────────────────────────────────────────────────────────

TAGS = 'SELECT count(*) FROM video_tags'
ICELAND = "SELECT count(*) FROM video_tags JOIN videos ON videos.id = video_id WHERE title = 'Iceland Ring Road'"
CARD = 'Iceland Ring Road'


def attach(app):
    app.click(CARD, 'checkbox')
    app.wait('후보 1편 · 1편 고름')
    app.click('고른 1편에 태그 붙이기', 'button')
    app.wait('1편에 태그를 붙였습니다.')
    return time.monotonic()


def tag_by_hand(app, title, tag):
    """태그 편집 창에서 영상에 태그를 직접 붙인다."""
    app.click(title, 'gridcell')
    app.click('태그 편집', 'button')
    app.wait('영상 태그')
    write(tag)
    time.sleep(0.4)
    key('Return')
    app.wait_js(f'[...document.querySelectorAll("[data-dialog-frame] [role=option]")].some(o => o.textContent.startsWith("{tag}"))')
    key('Escape')
    app.wait('영상 태그', gone=True)


def untag(app, title):
    """하나뿐인 태그를 뗀다."""
    app.click(title, 'gridcell')
    app.click('태그 편집', 'button')
    app.wait('붙은 태그 · 1')
    app.click('선택한 태그 떼기', 'button')
    app.wait('붙은 태그 · 0')
    key('Escape')
    app.wait('영상 태그', gone=True)


@scenario
def tags(folder, data):
    """태그 제안·되돌리기"""
    app = App(folder).start()
    for title in ('알프스 트레킹', '제주 바다 산책'):
        tag_by_hand(app, title, '여행')
    check('예시 두 편에 태그가 저장됨', rows(data, TAGS) == [(2,)])
    app.click('필터', 'button')
    app.click('여행 2', 'option')
    key('Escape')
    app.wait('표시 2개')
    shot('chip', app)
    app.click('비슷한 영상 제안', 'button')
    app.wait('후보 1편 · 0편 고름')
    text = app.web.text()
    check('태그 조건 줄의 단추로 제안 창이 열리고 닮은 영상만 체크가 꺼진 채 나옴',
          '장면 색인 완료된 6편 기준' in text and app.web.js(
              '[...document.querySelectorAll("[data-suggestion]")].map(c => c.textContent)')[0].startswith(CARD))
    shot('candidates', app)

    attach(app)
    shot('attached', app)
    check('붙이면 저장됨', rows(data, TAGS) == [(3,)] and rows(data, ICELAND) == [(1,)])
    app.click('되돌리기', 'button')
    app.wait('1편에서 태그를 다시 뗐습니다.')
    app.wait('후보 1편 · 0편 고름')
    shot('undone', app)
    check('제안 창에서 되돌리면 그때 붙은 태그만 떨어지고 체크가 꺼진 채 다시 나옴', rows(data, TAGS) == [(2,)] and rows(data, ICELAND) == [(0,)])

    attach(app)
    key('Escape')
    app.wait_js('!document.querySelector("[data-dialog-frame]")')
    app.wait('표시 3개')
    shot('closed', app)
    app.click('되돌리기', 'button')
    app.wait('표시 2개')
    app.wait_js('document.activeElement !== document.body')
    shot('closed-undone', app)
    check('창을 닫은 뒤에도 이어진 안내에서 되돌릴 수 있고 초점이 화면 안에 남음', rows(data, TAGS) == [(2,)])

    app.click('비슷한 영상 제안', 'button')
    app.wait('후보 1편 · 0편 고름')
    offered = attach(app)
    app.wait('1편에 태그를 붙였습니다.', gone=True)
    lasted = time.monotonic() - offered
    app.wait('비슷한 영상을 찾지 못했습니다.')
    shot('expired', app)
    check('되돌리기 안내가 약 8초 뒤 사라지고 태그는 남음', 6.5 < lasted < 9.5 and rows(data, TAGS) == [(3,)], f'{lasted:.1f}초')
    key('Escape')
    app.wait('표시 3개')

    # 모든 태그 관리에서도 같은 창이 열린다.
    app.click(CARD, 'gridcell')
    app.click('태그 편집', 'button')
    app.click('모든 태그 관리', 'button')
    app.wait_js('[...document.querySelectorAll("[data-dialog-frame] button")].some(b => b.textContent.includes("비슷한 영상 제안"))')
    shot('manage-tags', app)
    key('Escape')
    time.sleep(0.5)
    if app.web.js('!!document.querySelector("[data-dialog-frame]")'):
        key('Escape')
    app.wait_js('!document.querySelector("[data-dialog-frame]")')
    app.quit_from_settings()
    closed_well(app, '태그 작업 뒤 설정에서 종료', folder)
    check('종료 뒤 태그 세 줄이 남음', rows(data, TAGS) == [(3,)])


@scenario
def undo_then_quit(folder, data):
    """되돌리기 안내가 떠 있는 동안 종료"""
    with sqlite3.connect(data / 'library.sqlite3') as db:
        db.execute("DELETE FROM video_tags WHERE video_id = (SELECT id FROM videos WHERE title = 'Iceland Ring Road')")
    db.close()
    app = App(folder).start(cards=1)
    if '여행 2' in app.web.text() and '표시 2개' not in app.web.text():
        app.click('필터', 'button')
        app.click('여행 2', 'option')
        key('Escape')
    app.wait('표시 2개')
    app.click('비슷한 영상 제안', 'button')
    app.wait('후보 1편 · 0편 고름')
    offered = attach(app)
    key('Escape')
    app.wait('표시 3개')
    app.quit_from_tray('tray-menu-during-undo')
    inside = time.monotonic() - offered
    closed_well(app, '되돌리기 중 트레이에서 종료', folder)
    check('안내가 떠 있을 때 종료를 눌렀음', inside < 8, f'붙인 뒤 {inside:.1f}초')
    check('붙인 태그가 종료 뒤에도 남음', rows(data, ICELAND) == [(1,)])
    app = App(folder).start(cards=1)
    app.wait('표시 3개')
    check('다시 켜면 지난 되돌리기 안내는 없고 태그는 붙어 있음', '되돌리기' not in app.web.text())
    shot('reopened-tags', app)
    app.quit_from_settings()
    closed_well(app, '다시 켠 뒤 종료', folder)


# ── 완전 종료 ─────────────────────────────────────────────────────────────────────────────────────────────

@scenario
def saved_before_quit(folder, data):
    """종료 직전에 바꾼 것이 남는지"""
    app = App(folder).start(cards=1)
    app.front()
    user32.SetWindowPos(app.window(), None, 233, 141, 1180, 800, 0x0004)
    time.sleep(0.5)
    placed = app.frame()
    app.click('영상 제목 빠른 검색')
    write('종료 전에 복사한 글')
    key('ctrl+a', 'ctrl+c')
    time.sleep(0.3)
    key('ctrl+x')
    key('ctrl+8')
    app.click('키 배치', 'button')
    app.click('5초 앞으로 키 바꾸기', 'button')
    key('l')
    app.click('적용', 'button')
    shot('rebound', app)
    app.quit_from_settings()
    closed_well(app, '키를 바꾼 직후 종료', folder)
    pasted = subprocess.run(['powershell', '-NoProfile', '-Command', '[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-Clipboard'],
                            capture_output=True, encoding='utf-8', check=True, timeout=15).stdout.strip()
    check('앱에서 복사한 글이 종료 뒤에도 붙여넣어짐', pasted == '종료 전에 복사한 글', pasted)
    app = App(folder).start(cards=1)
    check('다시 켠 창이 같은 자리·크기', app.frame() == placed, f'{placed} → {app.frame()}')
    app.front()
    key('ctrl+8')
    app.click('키 배치', 'button')
    app.wait_js('[...document.querySelectorAll("td,[role=cell]")].some(c => /^L\\s*기본: →/.test(c.innerText.replace(/\\s+/g, " ")))')
    check('다시 켠 앱에 바꾼 키가 남음', True)
    shot('rebound-kept', app)
    app.quit_from_settings()
    closed_well(app, '설정을 본 뒤 종료', folder)


@scenario
def quit_while_playing(folder, data, turns):
    """재생하다가 트레이에서 종료"""
    codes = []
    for turn in range(turns):
        app = App(folder).start(cards=1)
        before = rows(data, 'SELECT count(*) FROM viewings')[0][0]
        marks = rows(data, 'SELECT count(*) FROM highlights')[0][0]
        app.click('제주 바다 산책', 'gridcell')
        key('Return')
        until(lambda before=before: rows(data, 'SELECT count(*) FROM viewings')[0][0] > before, '재생 시작', 20)
        # 첫 번째는 '보다 만'으로 세는 5%(4.5초)를 넘기고, 나머지는 잠깐 틀어본 채로 끝낸다.
        time.sleep(3 if turn else 7)
        key('Insert')
        time.sleep(0.4)
        if turn == 0:
            shot('playing', app)
        app.quit_from_tray(f'tray-menu-playing-{turn}')
        if turn == 0:
            closed_well(app, '재생 중 트레이에서 종료', folder)
        codes.append(app.ended()[0])
        viewed = rows(data, 'SELECT count(*) FROM viewings WHERE ended_at IS NOT NULL AND last_position > 1')[0][0]
        kept = rows(data, 'SELECT count(*) FROM highlights')[0][0]
        if (viewed, kept) != (before + 1, marks + 1):
            check(f'재생 중 종료 {turn + 1}번째: 시청 기록과 하이라이트가 저장됨', False, f'기록 {before}→{viewed}, 하이라이트 {marks}→{kept}')
    check(f'재생 중 종료 {turns}번 모두 코드 0', set(codes) == {0}, str(Counter(map(hex, codes))))
    check('재생 중 종료마다 시청 기록과 하이라이트가 저장됨', viewed >= turns and kept >= turns, f'시청 {viewed}, 하이라이트 {kept}')
    app = App(folder).start(cards=1)
    app.wait('보다 만')
    shot('viewing-kept', app)
    check('다시 켜면 보다 만 영상으로 보임', True)
    app.quit_from_settings()
    app.ended()


@scenario
def hidden_and_handoff(folder, data):
    """창을 닫아 숨긴 뒤 종료, 종료하자마자 다시 켜기"""
    app = App(folder).start(cards=1)
    app.front()
    user32.PostMessageW(app.window(), 0x0010, 0, 0)
    until(lambda: not app.window(), '창 숨김', 10)
    time.sleep(1)
    check('창을 닫으면 앱은 트레이에 남음', app.process.poll() is None)
    app.quit_from_tray('tray-menu-hidden')
    closed_well(app, '숨은 채 트레이에서 종료', folder)

    app = App(folder).start(cards=1)
    app.quit_from_settings()
    second = App(folder).start(cards=1)
    code, _ = app.ended()
    check('종료를 누르자마자 다시 켜면 앞 앱은 코드 0으로 끝나고 새 앱이 켜짐', code == 0 and second.process.poll() is None, f'{code:#x}')
    second.quit_from_settings()
    closed_well(second, '이어서 켠 앱 종료', folder)


@scenario
def without_debugging(folder, data):
    """시작 메뉴 바로가기로 켜고 종료"""
    link = next(Path(os.environ['APPDATA'], 'Microsoft/Windows/Start Menu/Programs').rglob('VideoCabinet.lnk'))
    app = App(folder)

    def found():
        return {pid for pid, path in installed_processes(folder).items() if path == app.exe.resolve()}

    before = found()
    os.startfile(link)
    (pid,) = until(lambda: found() - before, '바로가기로 켠 프로세스', 30)
    handle = kernel32.OpenProcess(0x00100000 | 0x1000 | 0x0001, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    app.cleanup.callback(kernel32.CloseHandle, handle)

    class Process:
        def __init__(self):
            self.pid = pid

        def poll(self):
            return None if kernel32.WaitForSingleObject(handle, 0) else self.wait(0)

        def kill(self):
            if not kernel32.TerminateProcess(handle, 1) and self.poll() is None:
                raise ctypes.WinError(ctypes.get_last_error())

        def wait(self, timeout):
            if kernel32.WaitForSingleObject(handle, int(timeout * 1000)):
                raise subprocess.TimeoutExpired('app', timeout)
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                raise ctypes.WinError(ctypes.get_last_error())
            return code.value
    app.process = Process()
    app.cleanup.callback(stop_if_running, app.process)
    until(app.window, '주 창', 60)
    time.sleep(6)
    app.front()
    shot('from-shortcut', app)
    app.quit_from_tray('tray-menu-shortcut')
    closed_well(app, '바로가기로 켠 앱 종료', folder)


@scenario
def reinstall(folder, data, setup):
    """종료 직후 덮어 설치"""
    app = App(folder).start(cards=1)
    app.quit_from_settings()
    app.ended()
    done = subprocess.run([str(setup), '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/LOG=.local/installed/reinstall.log'],
                          check=False)
    log = Path('.local/installed/reinstall.log').read_text(encoding='utf-8-sig', errors='replace')
    busy = [line for line in log.splitlines() if 'in use' in line.lower() or 'RestartManager found' in line]
    check('종료 직후 덮어 설치가 잠긴 파일 없이 끝남', done.returncode == 0 and not any('is using' in line for line in busy), f'코드 {done.returncode} {busy[:3]}')
    app = App(folder).start(cards=1)
    app.wait('표시 3개')
    check('덮어 설치 뒤에도 태그와 목록이 그대로', rows(data, TAGS) == [(3,)])
    app.quit_from_settings()
    closed_well(app, '덮어 설치 뒤 종료', folder)


@scenario
def dismiss_and_banner(folder, data):
    """제안 거절, 배너, 현재 폴더만"""
    dismissed = 'SELECT count(*) FROM dismissed_suggestions'
    app = App(folder).start(cards=1)
    app.wait('표시 3개')
    untag(app, CARD)
    app.wait('표시 2개')
    app.click('비슷한 영상 제안', 'button')
    app.wait('후보 1편 · 0편 고름')
    app.click(f'{CARD} 제안 거절', 'button')
    app.wait('비슷한 영상을 찾지 못했습니다.')
    shot('dismissed', app)
    check('제안을 거절하면 목록에서 빠지고 저장됨', rows(data, dismissed) == [(1,)])
    key('Escape')
    app.quit_from_settings()
    closed_well(app, '제안을 거절한 뒤 종료', folder)

    app = App(folder).start(cards=1)
    app.wait('표시 2개')
    app.click('비슷한 영상 제안', 'button')
    app.wait('비슷한 영상을 찾지 못했습니다.')
    check('다시 켜도 거절한 영상이 제안되지 않음', True)
    key('Escape')
    app.click('모두 지우기', 'button')
    tag_by_hand(app, CARD, '여행')
    check('태그를 직접 붙이면 거절이 풀림', rows(data, dismissed) == [(0,)])

    banner = '태그와 비슷한 영상 1편 제안'
    tag_by_hand(app, '심해의 빛 1화', '심해')
    tag_by_hand(app, '심해의 빛 2화', '심해')
    app.wait(banner)
    shot('banner', app)
    app.click('비슷한 영상 제안 알림 닫기', 'button')
    app.wait(banner, gone=True)
    untag(app, '심해의 빛 2화')
    tag_by_hand(app, '심해의 빛 2화', '심해')
    time.sleep(2)
    check('닫은 배너는 같은 예시로 다시 뜨지 않음', banner not in app.web.text())
    untag(app, '심해의 빛 1화')
    tag_by_hand(app, '심해의 빛 3화', '심해')
    app.wait(banner)
    app.click('보기', 'button')
    app.wait('후보 1편 · 0편 고름')
    check('새 예시가 생기면 배너가 다시 뜨고 제안 창을 엶', True)
    key('Escape')

    app.click('폴더 패널', 'button')
    app.click('여행', 'treeitem')
    app.click('필터', 'button')
    app.click('심해 2', 'option')
    key('Escape')
    app.click('비슷한 영상 제안', 'button')
    app.wait('후보 1편 · 0편 고름')
    app.click('현재 폴더만', 'checkbox')
    app.wait('‘여행’ 폴더에는 없습니다.')
    shot('folder-only', app)
    app.click('현재 폴더만', 'checkbox')
    app.wait('후보 1편 · 0편 고름')
    check('현재 폴더만을 켜고 끄면 후보가 폴더로 좁혀지고 돌아옴', True)
    key('Escape')
    app.quit_from_settings()
    closed_well(app, '배너를 본 뒤 종료', folder)


# ── 지난 버전에서 올리기 ───────────────────────────────────────────────────────────────────────────────────

# 지난 버전에서 만들어 새 버전에서도 그대로여야 하는 것. 열은 두 버전에 모두 있는 것만 적는다.
KEPT = {
    'watched_folders': 'path',
    'videos': 'id, fingerprint, title, duration, excluded',
    'locations': 'path, video_id',
    'tags': 'id, name',
    'video_tags': 'video_id, tag_id',
    'highlights': 'id, video_id, "start", "end", note',
    'viewings': 'id, video_id, started_at, ended_at, intervals, last_position',
    'series': 'id, name',
    'series_videos': 'series_id, video_id, position',
    'transcript_lines': 'id, ordinal, "start", "end", text',
    'translation_lines': 'line_id, text',
    'external_subtitle_lines': 'id, "start", "end", text',
}


def kept(data):
    return {table: sorted(rows(data, f'SELECT {columns} FROM {table}')) for table, columns in KEPT.items()}


def install(setup, name, folder):
    subprocess.run([str(setup), '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', f'/LOG=.local/installed/{name}.log'],
                   check=True)
    # 설치 프로그램만 성공하고 이전 앱이 남은 경우, 그 앱으로 DB를 다시 열어도 보존 검사가 통과할 수 있다.
    version = subprocess.run([str(folder / 'my-video-manager.exe'), '--version'], check=True, capture_output=True,
                             text=True, timeout=30).stdout.strip()
    if setup.name != f'VideoCabinet-Setup-{version}.exe':
        raise RuntimeError(f'{setup.name} 설치 후 실행 파일의 버전이 다름: {version!r}')
    check(f'{name} 설치 후 실행 파일의 버전이 일치함', True, version)


def seed_with(source, data, videos):
    """지난 버전의 코드로 라이브러리를 만든다. 새 코드로 만들면 DB가 이미 새 버전이라 지난 앱이 열지 못한다."""
    code = ('import sys; from pathlib import Path; import drive_app, my_video_manager\n'
            'source, data, videos = map(Path, sys.argv[1:])\n'
            'assert Path(my_video_manager.__file__).resolve().is_relative_to(source.resolve()), my_video_manager.__file__\n'
            'drive_app.seed(data, videos, False)')
    paths = os.pathsep.join(map(str, (Path(source) / 'src', Path(__file__).resolve().parent)))
    subprocess.run([sys.executable, '-c', code, str(source), str(data), str(videos)], env={**os.environ, 'PYTHONPATH': paths}, check=True)


@scenario
def upgrade_keeps_library(folder, data, args):
    """지난 버전에서 쓰던 라이브러리를 새 버전으로 열기"""
    install(args.old_setup, 'old-version', folder)
    use_bundled_ffmpeg(folder)
    videos = Path.home() / 'Videos/올리기 전'
    make_videos(videos)
    (videos / '여행/제주 바다 산책.ko.srt').write_text(drive_app.SUBTITLES, encoding='utf-8')
    seed_with(args.old_source, data, videos)
    app = App(folder).start()
    tag_by_hand(app, '알프스 트레킹', '여행')
    app.click('제주 바다 산책', 'gridcell')
    key('Return')
    until(lambda: rows(data, 'SELECT count(*) FROM viewings') == [(1,)], '지난 버전에서 재생 시작', 20)
    time.sleep(7)
    key('Insert')
    time.sleep(0.4)
    app.quit_from_tray('old-version-playing')
    closed_well(app, '지난 버전 종료', folder)
    before, old = kept(data), rows(data, 'PRAGMA user_version')[0][0]
    empty = [table for table, found in before.items() if not found]
    check('지난 버전에서 견줄 것이 모두 만들어짐', not empty, ' '.join(empty))

    install(args.setup, 'new-version', folder)
    app = App(folder).start()
    app.wait('보다 만')
    shot('upgraded', app)
    app.quit_from_settings()
    closed_well(app, '올린 뒤 종료', folder)
    after, new = kept(data), rows(data, 'PRAGMA user_version')[0][0]
    for table in KEPT:
        check(f'올린 뒤에도 {table} {len(before[table])}줄이 그대로', before[table] == after[table],
              '' if before[table] == after[table] else f'{len(after[table])}줄, 빠지거나 바뀐 것 {[row for row in before[table] if row not in after[table]][:3]}')
    print(f'DB 버전 {old} → {new}')


def crashes(since):
    """그동안 Windows가 남긴 앱 비정상 종료·멈춤 기록."""
    command = f"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$since = [DateTimeOffset]::FromUnixTimeSeconds({int(since)}).LocalDateTime
try {{
    Get-WinEvent -FilterHashtable @{{LogName='Application'; Id=1000,1001,1002; StartTime=$since}} -ErrorAction Stop |
        Where-Object {{ $_.Message -match 'my-video-manager|QtWebEngineProcess' }} |
        ForEach-Object {{ $_.Message.Split("`n")[0] }}
}} catch {{
    if ($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound,*') {{ exit 0 }}
    throw
}}
"""
    return subprocess.run(['powershell', '-NoProfile', '-Command', command], stdout=subprocess.PIPE,
                          encoding='utf-8', check=True, timeout=30).stdout.strip()


def in_fresh_home(args, steps):
    """기본 데이터 폴더를 새로 만들어 steps를 돌리고, 끝에 비정상 종료와 앱 로그를 본다."""
    from PySide6.QtGui import QGuiApplication
    application = QGuiApplication([])
    data, started = Path.home() / '.my-video-manager', time.time()
    if data.exists():
        sys.exit(f'{data}가 이미 있다. 일회용 러너에서만 돌린다')
    data.mkdir()
    steps(data)
    found = crashes(started)
    check('Windows 이벤트 로그에 앱 비정상 종료 기록이 없음', not found, found)
    logs = sorted((data / 'logs').glob('app.log*'))
    lines = [line for log in logs for line in log.read_text(encoding='utf-8').splitlines()]
    errors = [line for line in lines if ' ERROR ' in line] if logs else ['로그 없음']
    check('앱 로그에 오류가 없음', not errors, ' / '.join(errors[:5]))
    if args.mode == 'scenarios':
        playback_start(lines, args.turns)
    failures = sum(not passed for passed, *_ in RESULTS)
    print(f'\npassed={len(RESULTS) - failures} failures={failures}')
    if args.print_shots:
        for path in SHOTS:
            print(f'SHOT {path.name} {base64.b64encode(path.read_bytes()).decode()}')
    del application
    return int(failures > 0)


def playback_start(lines, turns):
    """Enter부터 첫 화면까지의 시간(#492). 러너는 GPU가 없어 PC보다 느리므로 값은 적기만 하고, 사람이 못 기다릴 만큼 느릴 때만 실패한다."""
    label = f'재생 {turns}번 모두 3초 안에 시작됨'
    try:
        stats = summary(playback_times(lines))
    except ValueError as error:
        check(label, False, str(error))
        return
    check(label, stats['count'] == turns and stats['max_ms'] < 3000,
          f"{stats['count']}번, 중앙값 {stats['median_ms']:g}ms, 95백분위 {stats['p95_ms']}ms, 가장 느림 {stats['max_ms']}ms")


def scenarios(args):
    def steps(data):
        use_bundled_ffmpeg(args.app)
        videos = Path.home() / 'Videos/영상'
        make_videos(videos)
        drive_app.seed(data, videos, True)
        tags(args.app, data)
        undo_then_quit(args.app, data)
        saved_before_quit(args.app, data)
        quit_while_playing(args.app, data, args.turns)
        hidden_and_handoff(args.app, data)
        without_debugging(args.app, data)
        if args.setup:
            reinstall(args.app, data, args.setup)
        dismiss_and_banner(args.app, data)
    return in_fresh_home(args, steps)


def upgrade(args):
    failed = in_fresh_home(args, lambda data: upgrade_keeps_library(args.app, data, args))
    data = Path.home() / '.my-video-manager'
    data.rename(data.with_name('.my-video-manager-upgraded'))
    return failed


# ── 종료 되풀이 ───────────────────────────────────────────────────────────────────────────────────────────

SKIPPED = '끄지 못해 건너뜀'


def quit_worker(args):
    """켜고 트레이 메뉴로 끝내기를 되풀이한다. 창 여럿이 함께 떠 있으므로 키도 메뉴 창에 직접 보낸다."""
    from PySide6.QtCore import QLockFile
    menu_lock = QLockFile(str(args.data.parent / 'tray-menu.lock'))
    deadline, codes = time.monotonic() + args.seconds, []
    while time.monotonic() < deadline and codes[:3] != [SKIPPED] * 3:
        app = App(args.app, args.data)
        started = False
        try:
            app.start()
            started = True
            main = {handle for handle, *_, shown in windows(app.process.pid) if shown}
            time.sleep(1.2 + (len(codes) % 4) * 0.4)
            for attempt in range(6):
                try:
                    # 네 작업자가 같은 데스크톱에서 서로의 팝업을 닫지 않도록 메뉴 조작만 차례로 한다.
                    stage = '메뉴 열기'
                    if not menu_lock.tryLock(12000):
                        raise AssertionError('다른 작업자의 트레이 조작이 끝나지 않았습니다.')
                    try:
                        menu = app.tray_menu(3)
                        stage = '종료 키 입력'
                        for code in (KEYS['Up'], KEYS['Return']):
                            if not user32.PostMessageW(menu, 0x0100, code, 1):
                                raise AssertionError('트레이 메뉴에 키를 전달하지 못했습니다.')
                            # Enter를 누른 순간 메뉴가 사라질 수 있다. 키를 떼지 못해도 종료 코드는 기다린다.
                            if not user32.PostMessageW(menu, 0x0101, code, 0xC0000001) and code != KEYS['Return']:
                                raise AssertionError('트레이 메뉴에서 키를 떼지 못했습니다.')
                            time.sleep(0.1)
                    finally:
                        menu_lock.unlock()
                    stage = '종료 대기'
                    codes.append(hex(app.ended(6)[0]))
                    break
                except (AssertionError, SystemExit) as error:
                    # 주 창이 그대로면 종료가 시작되지 않았다. 다른 앱이 켜지며 메뉴가 닫혔거나 시작 검사 중이라는 안내가 떴다.
                    if not app.window():
                        code = app.process.poll()
                        if stage != '종료 대기' and code is not None:
                            raise  # Enter를 보내기도 전에 스스로 종료된 경우다.
                        if code is None:
                            print(f'ERROR {args.data.name} #{len(codes)} {stage} {attempt+1}회차: {error!r}', flush=True)
                        codes.append('종료 중 멈춤' if code is None else hex(code))
                        app.process.kill()
                        app.process.wait()
                        break
                    if attempt == 5:
                        raise
                    for handle, *_, shown in windows(app.process.pid):
                        if shown and handle not in main:
                            user32.PostMessageW(handle, 0x0010, 0, 0)
                    time.sleep(1)
        except (Exception, SystemExit):
            logger.exception('종료 반복 검사 실패 | %s #%d', args.data.name, len(codes))
            if app.process is None:
                codes.append('시작하지 못함')
                break
            # 건너뜀은 켜진 앱이 살아 있는데 메뉴로 끄지 못한 때뿐이다. 켜지지 못했거나 스스로 끝났으면 앱의 실패다.
            code = app.process.poll()
            if code is not None:
                codes.append(f'끄기 전에 끝남 {hex(code)}')
            else:
                codes.append(SKIPPED if started else '시작하지 못함')
            app.process.kill()
            app.process.wait()
        if rows(args.data, 'PRAGMA quick_check') != [('ok',)]:
            codes.append('DB 손상')
    print('CODES ' + json.dumps(codes, ensure_ascii=False), flush=True)
    return 0


def use_bundled_ffmpeg(folder):
    ffmpeg = next(Path(folder).rglob('ffmpeg.exe'), None)
    if ffmpeg:
        os.environ['PATH'] = f'{ffmpeg.parent}{os.pathsep}{os.environ["PATH"]}'


def quits(args):
    from datetime import datetime, timezone

    from my_video_manager.core import AppCore
    started, base = time.time(), Path(tempfile.mkdtemp(prefix='mvm-quits-'))
    (base / 'seed').mkdir()
    use_bundled_ffmpeg(args.app)
    make_videos(base / '영상')
    drive_app.seed(base / 'seed', base / '영상', False)
    # 수백 번 켜는 동안 GitHub에 업데이트를 묻지 않는다.
    core = AppCore(media=None, clock=lambda: datetime.now(timezone.utc), database=base / 'seed/library.sqlite3')
    core.set_automatic_update_check_enabled(False)
    core.close()
    workers = []
    for number in range(args.workers):
        shutil.copytree(base / 'seed', base / f'data{number}')
        workers.append(subprocess.Popen([sys.executable, __file__, '_worker', '--app', str(args.app), '--data', str(base / f'data{number}'),
                                         '--seconds', str(args.seconds)], stdout=subprocess.PIPE, encoding='utf-8'))
    codes = Counter()
    for worker in workers:
        for line in worker.communicate()[0].splitlines():
            if line.startswith('CODES '):
                codes.update(json.loads(line[6:]))
            else:
                print(line)
        if worker.returncode:
            codes['결과 없이 끝난 작업자'] += 1
    skipped = codes.pop(SKIPPED, 0)
    print(f'QUITS total={sum(codes.values())} {dict(codes)}, 검사가 끄지 못해 건너뜀 {skipped}')
    print('이벤트 로그:', dict(Counter(crashes(started).splitlines())) or '없음')
    return int(set(codes) != {'0x0'})


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('mode', choices=('upgrade', 'scenarios', 'quits', '_worker'))
    parser.add_argument('--app', type=Path, required=True, help='my-video-manager.exe가 있는 설치 폴더')
    parser.add_argument('--setup', type=Path, help='새 설치 파일. scenarios에 주면 종료 직후 덮어 설치도 본다')
    parser.add_argument('--old-setup', type=Path, help='upgrade에서 먼저 설치할 지난 버전의 설치 파일')
    parser.add_argument('--old-source', type=Path, help='같은 지난 버전의 소스 폴더')
    parser.add_argument('--turns', type=int, default=8, help='재생 중 종료를 되풀이할 횟수')
    parser.add_argument('--seconds', type=int, default=600)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--data', type=Path)
    parser.add_argument('--print-shots', action='store_true', help='스크린샷을 base64로 로그에도 찍는다')
    args = parser.parse_args()
    if sys.platform != 'win32':
        sys.exit('Windows 전용이다. Linux에서는 scripts/drive_app.py를 쓴다')
    (drive_app.ROOT / '.local/installed').mkdir(parents=True, exist_ok=True)
    return {'upgrade': upgrade, 'scenarios': scenarios, 'quits': quits, '_worker': quit_worker}[args.mode](args)


if __name__ == '__main__':
    sys.exit(main())
