"""재생 조작 줄 검사.

python scripts/check_playback_controls.py --offscreen
python ~/.agent-orchestra/bin/desktop_lock.py run --owner <이름> -- .venv/Scripts/python.exe scripts/check_playback_controls.py --real

--offscreen은 가짜 플레이어로 1100×720(가장 넓은 상태 포함)과 더 좁은 창의 조작 줄이 넘치지 않는지, 음성 트랙 셋이 든 음량 팝업,
재생 메뉴와 속도 하위 메뉴(조작 줄에서 옮긴 대사·하이라이트·무작위·속도 항목),
음량 단추부터 짧게 줄이는지 보고 위젯 grab 이미지를 남긴다. 모아보기 단추가 더해진 가장 넓은 줄과
그 전체 화면 구성(1280 폭), 늘 보이는 화면 번역 단추, 무작위 이어 재생을 켜고 가장 긴 범위 이름을 보인 줄(창 모드·전체 화면)도 재고, 상태별 남은 폭(slack)과 더 줄여 확보할 수 있는 폭(reducible)을 결과 JSON에 남긴다.
--real은 데스크톱 잠금 안에서 합성 영상과 실제 mpv, Windows 마우스·키 입력으로 단추 클릭, Tab 이동,
단추 초점에서의 재생 키, 재생 메뉴의 하이라이트·구간 항목, 속도 하위 메뉴 고르기와 목록 밖 속도 표시,
재생 메뉴 '설정'(창 모드·전체 화면), 전체 화면 조작 줄의 '목록으로'·'전체 화면 끄기', 키 안내 마우스 닫기,
전체 화면 모아보기의 ⇤ ⇥ ↻ 반복·⏮ ⏭ 단추 클릭을 확인한다.
실창에서는 화면 캡처를 하지 않는다. 데이터는 worktree 밖 임시 폴더에 만들고 지운다.
--real --trace-focus는 속도 목록 단계 앞뒤의 전경 창·Win32 초점·Qt 활성 상태를 '[probe …]' 줄로 찍는다(#359 판별용).
"""

import argparse
import ctypes
import ctypes.wintypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
mode = parser.add_mutually_exclusive_group(required=True)
mode.add_argument('--offscreen', action='store_true')
mode.add_argument('--real', action='store_true')
parser.add_argument('--output', type=Path, default=Path('.local/playback-controls'))
parser.add_argument('--trace-focus', action='store_true',
                    help='--real에서 속도 목록 단계의 전경 창·초점 상태를 찍는다')
args = parser.parse_args()
os.environ['QT_QPA_PLATFORM'] = 'offscreen' if args.offscreen else 'windows'

from PySide6.QtCore import QEventLoop, QPoint, Qt, QTimer
from PySide6.QtGui import QCursor, QFontDatabase, QGuiApplication, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from my_video_manager.audio import AudioTrack
from my_video_manager.core import AppCore, Command, CommandType, MediaInfo
from my_video_manager.random_continuous_play import RandomPlayScope
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.translation import TranslatedLine
from my_video_manager.playback_page import tool_button_menu_point
from my_video_manager.ui import MainWindow


class Media:
    def read(self, path):
        return MediaInfo(120, 'matroska')

    def capture(self, path, destination, seconds):
        pass


class Transcriber:
    def transcribe(self, *args, **kwargs):
        return TranscriberResult('ko', (TranscriptSegment(0, 55, '카드로 결재 할수 있어요.'),), model="large-v3")


class Translator:
    def translate(self, lines, *args, **kwargs):
        return tuple(TranslatedLine(line.id, line.text.replace('할수', '할 수')) for line in lines)


class Player:
    """offscreen 배치 확인용 가짜 플레이어."""

    def __init__(self, surface):
        self.options, self.paused = (1, True), False
        # 음량 팝업의 음성 트랙 목록(언어·제목·채널이 다 있는 트랙, 언어만, 이름 없는 트랙).
        self.tracks = (AudioTrack(1, 1, 'jpn', '원어', '5.1', default=True, selected=True),
                       AudioTrack(2, 2, 'kor', '한국어 더빙', '2ch'), AudioTrack(3, 3))

    def audio_tracks(self):
        return self.tracks

    def play(self, path, start, *, subtitle):
        pass

    def close(self):
        pass

    def take_positions(self):
        return ()

    def take_eof(self):
        return False

    def playback_options(self):
        return self.options

    def apply_playback_options(self, options):
        self.options = options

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


def wait(predicate, label, seconds=10):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f'대기 시간 초과: {label}')
        settle(20)


def fits(page):
    """조작 줄의 최소 폭이 줄 폭 안이고, 보이는 단추가 모두 줄 안에서 눌리지(잘리지) 않는다.

    진행 막대 오른쪽의 시각도 막대 줄 안에서 잘리지 않고, 진행 막대는 줄 폭의 절반 넘게 남는다.
    """
    row = page.controls.layout()
    widgets = [widget for widget in (*page.control_buttons, page.menu_button, page.open_range_label)
               if widget.isVisible()]
    inside = all(widget.geometry().right() < page.controls.width() for widget in widgets)
    clock = page.position_label
    whole = all(widget.width() >= widget.sizeHint().width() for widget in (*widgets, clock))
    clock_inside = clock.geometry().right() <= page.bottom_bar.contentsRect().right()
    progress = page.progress.width() > page.controls.width() / 2
    return row.minimumSize().width() <= page.controls.width() and inside and whole and clock_inside and progress


def offscreen(app, directory, result):
    # Windows offscreen 플러그인은 시스템 글꼴을 자동 열거하지 않는 경우가 있다.
    for name in ('malgun.ttf', 'malgunbd.ttf', 'segoeui.ttf', 'seguisym.ttf', 'seguiemj.ttf'):
        QFontDatabase.addApplicationFont(str(Path(os.environ['WINDIR']) / 'Fonts' / name))
    core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), database=directory / 'library.sqlite3',
                   transcriber=Transcriber(), translator=Translator())
    for index in (1, 2):
        path = directory / f'아주 긴 제목의 강의 영상 {index:02}강.mkv'
        path.write_bytes(bytes([index]))
        core.add_file(path)
    video_id = core.videos()[0].id
    # 다듬은 자막이 가장 긴 자막 종류 이름표다. 한국어 받아쓰기 → 자동 다듬기 요청 → 다듬기 완료를 코어로 만든다.
    core.request_subtitles(video_id)
    assert core.process_next_subtitle().state == 'completed'
    assert core.process_next_translation().state == 'completed'
    window = MainWindow(core, player_factory=Player)
    window.subtitles.timer.stop()
    window.translations.timer.stop()
    window.resize(1100, 720)
    window.show()
    window.play(video_id)
    window.sync_position()
    page = window.playback_page

    def check(name, language, compact=()):
        """compact는 이 상태에서 짧게 줄어야 하는 단추. 줄이는 순서(음량 먼저)를 지켜야 한다."""
        settle()
        # 위치 갱신(0.1초)이 의도한 상태를 되돌렸으면 여기서 실패한다.
        assert page._subtitle_language[0] == language, (name, page._subtitle_language)
        row = page.controls.layout()
        assert fits(page), (name, row.minimumSize().width() - page.controls.width(), row.spacing(),
                            [(b.accessibleName()[:12], b.text(), b.width(), b.sizeHint().width())
                             for b in (*page.control_buttons, page.menu_button) if b.isVisible()])
        # 자막·원어 전환·화면 번역은 자막 메뉴 단추 하나로 묶여, 영상마다 줄이 밀리지 않는다.
        assert page.subtitles_button.isVisible() and page.onscreen_action.isEnabled(), name
        shortened = [button for button in page.compact_order if button.compact]
        # 짧은 글자가 따로 없는 단추(창 모드의 전체 화면)와 숨은 단추(일반 재생의 모아보기 단추)는 순서에서 건너뛴다.
        order = [button for button in page.compact_order
                 if button.compact or (button.compact_saving() > 0 and not button.isHidden())]
        assert shortened == order[:len(shortened)], (name, [b.accessibleName() for b in shortened])
        assert set(compact) <= set(shortened), (name, [b.accessibleName() for b in shortened])
        if not compact:
            assert not shortened, (name, [b.accessibleName() for b in shortened])
        # 아이콘·값만 남은 단추도 기능 이름(툴팁·접근성 이름)은 그대로다.
        assert all(button.toolTip() and button.accessibleName() for button in page.control_buttons), name
        result.setdefault('compact', {})[name] = [button.accessibleName() for button in shortened]
        # 줄인 뒤 줄에 남는 폭. 뒤 이슈가 단추를 더할 때 기준으로 쓴다.
        result.setdefault('slack', {})[name] = page.controls.width() - page.controls.layout().minimumSize().width()
        result.setdefault('spacing', {})[name] = page.controls.layout().spacing()
        result.setdefault('reducible', {})[name] = sum(button.compact_saving() for button in page.compact_order
                                                       if not button.compact and not button.isHidden())
        image = args.output / f'playback-{name}.png'
        assert window.grab().save(str(image))
        result['passed'].append(name)
        result['images'].append(str(image))

    window.core.toggle_subtitle_language()
    assert core.playback_subtitle_language == 'original'
    # 조작 줄은 창 모드에서도 영상 위에 뜨므로 폭은 영상 폭이다. 하이라이트 패널이 열려 있어 그만큼 좁아져도
    # 대사·하이라이트·무작위·속도를 재생 메뉴로 옮긴 뒤로는 줄이지 않고 들어간다.
    assert page.highlights_panel.isVisible()
    check('plain-highlights-open', '원어 자막')
    # 아래 창 모드 기준은 패널을 접어 영상이 창 폭 전체를 쓸 때다.
    page.toggle_highlights()
    assert not page.highlights_panel.isVisible()
    # 자막 단추 셋을 메뉴 하나로 묶은 뒤로 1100 폭 일반 줄은 줄이지 않아도 들어간다.
    check('plain', '원어 자막')
    volume_popup(window, page, result)
    playback_menu(window, page, result)
    # 열린 구간('구간 끝내기')·목록 밖 긴 속도·자막 꺼짐·일시정지와 다듬은 자막이 함께 보이는 가장 넓은 창 모드 줄.
    # 1100 폭에서도 줄이지 않고 들어간다.
    window.core.toggle_subtitle_language()
    assert core.playback_subtitle_language == 'translated'
    core.playback.report(10)
    window.core.execute_highlight_command(Command(CommandType.RANGE_HIGHLIGHT))
    window.player.options = (99.75, False)
    window.player.paused = True
    window.sync_position()
    check('widest', '다듬은 자막')
    assert page.open_range_label.isVisible() and page.pause_button.icon_name == 'play'
    assert page.range_button.isChecked() and page.range_button.accessibleName() == '구간 하이라이트 끝내기'
    assert page.range_button.label == '구간 끝내기' and page.range_button.icon_name == 'brackets'
    assert page.subtitles_button.label == '자막 꺼짐' and page.speed_button.label == '속도 99.75×'
    # 전체 화면 줄에는 '목록으로'와 '전체 화면 끄기'가 더해진다. 최소 창 폭(1100)의 화면에서 그 구성을 잰다.
    fullscreen_bar(page, True)
    check('fullscreen-widest-1100', '다듬은 자막')
    assert page.position_label.text().startswith('00:00:10<') and '/ 00:02:00<' in page.position_label.text()
    fullscreen_bar(page, False)
    random_scope(window, page, check)
    # 1100보다 좁은 창에서도 줄이지 않고 들어간다. 속도는 재생 메뉴의 하위 메뉴 이름에 보인다.
    window.resize(1040, 720)
    check('narrow', '다듬은 자막')
    page.update_menu_actions()
    assert page.speed_menu.title() == '재생 속도 99.75×', page.speed_menu.title()
    window.resize(1100, 720)
    page.key_guide_action.trigger()
    settle()
    assert page.help_panel.isVisible()
    assert page.help_panel.grab().save(str(args.output / 'playback-key-guide.png'))
    page.help_panel.close_button.click()
    assert not page.help_panel.isVisible()
    result['passed'].append('key-guide-close-button')
    reel(window, page, check)
    window.tray.quit()
    core.close()


def volume_popup(window, page, result):
    """음량 팝업(음량 막대·음소거·음량 평준화·음성 트랙 셋)을 단추 자리에 열어 찍는다. 화면 안에 들어가야 한다."""
    page.reveal_bar()
    menu = page.volume_menu
    menu.popup(page.menu_anchor_point(menu))
    settle()
    panel = page.audio_panel
    assert [button.text() for button in panel.track_buttons] == ['일본어 · 원어 · 5.1', '한국어 · 한국어 더빙 · 2ch',
                                                                 '트랙 3'], [b.text() for b in panel.track_buttons]
    assert panel.track_buttons[0].isChecked() and not panel.no_audio_label.isVisible()
    assert window.screen().availableGeometry().contains(menu.geometry()), menu.geometry()
    # 팝업은 따로 뜬 창이라 창 이미지 위에 팝업 자리대로 겹쳐 그린다.
    shot = window.grab()
    painter = QPainter(shot)
    painter.drawPixmap(window.mapFromGlobal(menu.pos()), menu.grab())
    painter.end()
    image = args.output / 'playback-volume-popup.png'
    assert shot.save(str(image))
    menu.close()
    settle()
    result['passed'].append('volume-popup')
    result['images'].append(str(image))


def playback_menu(window, page, result):
    """조작 줄에서 옮긴 대사·하이라이트·무작위·속도 항목이 든 재생 메뉴와 속도 하위 메뉴를 열어 찍는다. 화면 안에 들어가야 한다."""
    page.reveal_bar()
    menu = page.menu
    # 마우스로 메뉴 단추를 누를 때와 같은 자리(단추 아래, 자리가 없으면 위)에 연다.
    page.update_menu_actions()
    menu.popup(tool_button_menu_point(page.menu_button, menu))
    settle()
    names = [action.text().split('\t')[0] for action in menu.actions() if action.isVisible()]
    assert names.index('이전 대사') < names.index('지점 하이라이트 추가') < names.index('무작위 이어 재생'), names
    menu.setActiveAction(page.speed_action)
    QTest.keyClick(menu, Qt.Key.Key_Right)  # 속도 하위 메뉴
    settle()
    assert page.speed_menu.isVisible()
    screen = window.screen().availableGeometry()
    assert screen.contains(menu.geometry()) and screen.contains(page.speed_menu.geometry())
    # 메뉴가 창 아래로 나갈 수 있어 창과 두 메뉴를 모두 담는 크기에 겹쳐 그린다.
    area = window.frameGeometry().united(menu.geometry()).united(page.speed_menu.geometry())
    shot = QPixmap(area.size())
    shot.fill(Qt.GlobalColor.black)
    painter = QPainter(shot)
    painter.drawPixmap(window.geometry().topLeft() - area.topLeft(), window.grab())
    for popup in (menu, page.speed_menu):
        painter.drawPixmap(popup.pos() - area.topLeft(), popup.grab())
    painter.end()
    image = args.output / 'playback-menu.png'
    assert shot.save(str(image))
    page.speed_menu.close()
    menu.close()
    settle()
    result['passed'].append('playback-menu')
    result['images'].append(str(image))


def random_scope(window, page, check):
    """무작위 이어 재생을 켜고 가장 긴 범위 이름(긴 태그 이름 + 외 n)을 보인 가장 넓은 줄. 끝나면 끈다."""
    core = window.core
    # 무작위 단추는 조작 줄에서 빠져 숨은 채 상태만 든다. 재생 메뉴 항목이 그 상태를 따른다.
    assert not page.random_button.isHidden() and page.random_scope_button.isHidden()
    page.button_actions[page.random_button].trigger()
    assert core.random_continuous_enabled and page.random_button.isChecked()
    assert core.random_continuous_scope.kind == 'list' and not page.random_scope_button.isHidden()
    page.update_menu_actions()
    assert page.button_actions[page.random_scope_button].isVisible()
    # 직접 고른 재생은 라이브러리 현재 결과에서 시작한다.
    assert page.random_scope_button.label == '현재 결과 2편', page.random_scope_button.label
    video_ids = tuple(video.id for video in core.videos())
    tags = [core.add_video_tag(video_ids[0], '아주긴태그이름이들어간음악영상모음'),
            *(core.add_video_tag(video_ids[1], f'태그 {index}') for index in range(99))]
    core.set_random_continuous_scope(RandomPlayScope('tags', tag_ids=tuple(tag.id for tag in tags)))
    window.sync_position()
    assert page.random_scope_button.label == '태그: 아주긴태그이름… 외 99', page.random_scope_button.label
    check('random-widest', '다듬은 자막')
    fullscreen_bar(page, True)
    check('random-fullscreen-widest-1100', '다듬은 자막')
    fullscreen_bar(page, False)
    page.button_actions[page.random_button].trigger()
    assert not core.random_continuous_enabled and page.random_scope_button.isHidden()


def fullscreen_bar(page, enabled):
    """창 크기는 그대로 두고 전체 화면 조작 줄 구성(목록 단추·전체 화면 끄기)을 보인다."""
    page.set_fullscreen(enabled)
    if enabled:
        page.bottom_bar.show()


def reel(window, page, check):
    """하이라이트 모아보기 중의 조작 줄. 모아보기 단추 셋이 더해진 가장 넓은 줄과 모아보기를 끝낸 줄."""
    core = window.core
    core.playback.report(20)
    core.execute_highlight_command(Command(CommandType.RANGE_HIGHLIGHT))  # 열린 구간을 닫아 첫 항목으로 쓴다.
    core.playback.report(30)
    core.execute_highlight_command(Command(CommandType.POINT_HIGHLIGHT))
    window.reel.start()
    assert core.reel_playback is not None and all(button.isVisible() for button in page.reel_buttons)
    assert page.random_button.isHidden() and page.random_scope_button.isHidden()
    # 열린 구간('구간 끝내기')·목록 밖 긴 속도·자막 꺼짐·일시정지·다듬은 자막에 반복 켜짐까지 함께 보이는 줄.
    # 한국어 영상은 다듬은 자막으로 시작한다.
    assert core.playback_subtitle_language == 'translated'
    core.playback.report(core.reel_playback.start + 1)
    core.execute_highlight_command(Command(CommandType.RANGE_HIGHLIGHT))
    window.player.options = (99.75, False)
    window.player.paused = True
    page.reel_repeat_button.click()
    window.sync_position()
    assert core.reel_repeat and page.reel_repeat_button.isChecked()
    assert page.reel_repeat_button.label == '반복 켜짐'
    # 1100 폭에서 반복·열린 구간 표시까지 줄이지 않고 들어간다.
    check('reel-widest', '다듬은 자막')
    assert page.open_range_label.text() == '구간 시작 00:00:11' and page.reel_repeat_button.icon_name == 'repeat'
    # 전체 화면 줄에는 '모아보기 목록'과 '전체 화면 끄기'가 더해진다. 최소 창 폭(1100)과 흔한 가장 작은 화면 폭(1280)의
    # 화면에서 그 구성을 잰다. 두 폭 모두 줄이지 않고 들어간다.
    fullscreen_bar(page, True)
    check('reel-fullscreen-bar-1100', '다듬은 자막')
    assert page.controls.layout().spacing() == 8
    assert page.position_label.text().startswith('00:00:11<') and '/ 00:02:00<' in page.position_label.text()
    assert page.list_button.text() == '모아보기 목록' and page.list_button.toolTip() == '모아보기 목록 · Esc'
    assert page.list_button.accessibleName() == '모아보기 목록'
    window.resize(1280, 720)
    check('reel-fullscreen-bar-1280', '다듬은 자막')
    fullscreen_bar(page, False)
    window.resize(1100, 720)
    window.end_playback()
    assert not any(button.isVisible() or not button.isHidden() for button in page.reel_buttons)


def real(app, directory, result):
    from my_video_manager.adapters import FFmpegMediaReader
    user32 = ctypes.windll.user32
    source = directory / '실창 조작 줄.mp4'
    subprocess.run([FFmpegMediaReader().ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=24',
                    '-t', '120', '-c:v', 'libx264', '-preset', 'ultrafast', '-y', str(source)], check=True)
    core = AppCore(media=FFmpegMediaReader(), clock=lambda: datetime.now(timezone.utc),
                   database=directory / 'library.sqlite3')
    core.add_file(source)
    window = MainWindow(core)
    window.move(40, 40)
    window.resize(1100, 720)
    window.show()
    window.raise_()
    window.activateWindow()
    assert QTest.qWaitForWindowActive(window, 5000), '앱 창 활성화 실패'
    # 다른 앱(IDE 등)이 검사 창 위로 올라와 OS 클릭을 가로채지 않게 검사 동안만 z 순서를 맨 위로 둔다.
    # Qt 창 플래그는 바꾸지 않으므로 활성화·초점 동작은 앱과 같다.
    user32.SetWindowPos(int(window.winId()), -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
    page = window.playback_page
    window.play(core.videos()[0].id)
    wait(lambda: core.playback.position > 1, '재생 시작')

    def point(widget):
        """Qt 논리 좌표의 위젯 가운데를 Windows 물리 좌표로 바꾼다. 창은 원점에 있는 주 화면에 둔다."""
        assert widget.screen().geometry().topLeft() == QPoint(0, 0), '주 화면 밖의 창'
        ratio = widget.screen().devicePixelRatio()
        center = widget.mapToGlobal(widget.rect().center())
        return round(center.x() * ratio), round(center.y() * ratio)

    def click(widget):
        x, y = point(widget)
        user32.SetCursorPos(x, y)
        settle(80)
        # 조작 줄은 창 모드에서도 마우스가 멈추면 숨는다. 커서를 옮긴 움직임으로 다시 보일 때까지 기다린다.
        wait(widget.isVisible, f'{widget.accessibleName() or widget.objectName()}: 조작 줄 표시')
        # 커서 아래 위젯을 먼저 확인해 OS 입력 누락(다른 창이 가림 등)과 제품 실패를 구분한다.
        under = QApplication.widgetAt(QCursor.pos())
        if under is not widget:
            hwnd = user32.WindowFromPoint(ctypes.wintypes.POINT(x, y))
            title, kind, pid = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256), ctypes.c_ulong()
            user32.GetWindowTextW(hwnd, title, 256)
            user32.GetClassNameW(hwnd, kind, 256)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            rect = ctypes.wintypes.RECT()
            root = user32.GetAncestor(hwnd, 2)
            user32.GetWindowRect(root, ctypes.byref(rect))
            topmost = bool(user32.GetWindowLongW(root, -20) & 0x8)
            print(f'가린 창: {title.value!r} {kind.value!r} pid {pid.value} (이 프로세스 {os.getpid()})'
                  f' 영역 {(rect.left, rect.top, rect.right, rect.bottom)} 항상 위 {topmost}')
        assert under is widget, (f'커서 아래가 {under!r}({QCursor.pos()}), 기대 {widget.accessibleName()}'
                                 f' · 활성 창 {QApplication.activeWindow()!r} · 창 {window.geometry()}'
                                 f' · 화면 {widget.screen().geometry()} ×{widget.screen().devicePixelRatio()}'
                                 f' · 위젯 {widget.mapToGlobal(widget.rect().center())}')
        user32.mouse_event(0x0002, 0, 0, 0, 0)
        user32.mouse_event(0x0004, 0, 0, 0, 0)
        settle(250)

    def press(vk, extended=False):
        flag = 0x1 if extended else 0
        user32.keybd_event(vk, 0, flag, 0)
        user32.keybd_event(vk, 0, flag | 0x2, 0)
        settle(250)

    def passed(name):
        assert window.isActiveWindow(), f'{name}: 앱 창이 활성 창이 아님'
        result['passed'].append(name)

    # 전경 창 진단은 반환형을 따로 정한 user32로 읽어, 위 입력 호출의 기본 설정을 건드리지 않는다.
    trace_user32 = ctypes.WinDLL('user32')
    trace_user32.GetForegroundWindow.restype = ctypes.c_void_p
    trace_user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    trace_user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    trace_user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]

    class GuiThreadInfo(ctypes.Structure):
        _fields_ = [('cbSize', ctypes.c_ulong), ('flags', ctypes.c_ulong), ('hwndActive', ctypes.c_void_p),
                    ('hwndFocus', ctypes.c_void_p), ('hwndCapture', ctypes.c_void_p),
                    ('hwndMenuOwner', ctypes.c_void_p), ('hwndMoveSize', ctypes.c_void_p),
                    ('hwndCaret', ctypes.c_void_p), ('rcCaret', ctypes.wintypes.RECT)]

    def describe(hwnd):
        """창 핸들의 (핸들, class, 제목, 자기 프로세스 여부). 창이 없으면 None."""
        if not hwnd:
            return None
        kind, title, pid = ctypes.create_unicode_buffer(128), ctypes.create_unicode_buffer(128), ctypes.c_ulong()
        trace_user32.GetClassNameW(hwnd, kind, 128)
        trace_user32.GetWindowTextW(hwnd, title, 128)
        trace_user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return hex(hwnd), kind.value, title.value, 'own' if pid.value == os.getpid() else f'pid {pid.value}'

    def probe(label):
        """--trace-focus일 때만 전경 창·전경 스레드의 초점/캡처·Qt 활성 상태를 한 줄로 찍는다."""
        if not args.trace_focus:
            return
        info = GuiThreadInfo(cbSize=ctypes.sizeof(GuiThreadInfo))
        trace_user32.GetGUIThreadInfo(0, ctypes.byref(info))  # 0: 전경 스레드
        print(f'[probe {label}] main={hex(int(window.winId()))}'
              f' fg={describe(trace_user32.GetForegroundWindow())} focus={describe(info.hwndFocus)}'
              f' capture={describe(info.hwndCapture)} qtActive={QApplication.activeWindow()!r}'
              f' qtFocusWindow={QGuiApplication.focusWindow()!r} qtFocusWidget={QApplication.focusWidget()!r}'
              f' state={QGuiApplication.applicationState()}', flush=True)

    def popup_shown(menu):
        # QMenu.show 직후에는 보인다고 해도 Windows가 아직 항목 클릭을 받을 수 없다.
        handle = menu.windowHandle()
        return menu.isVisible() and handle is not None and handle.isExposed()

    def choose(button, menu, text, *submenu):
        """단추로 연 메뉴에서 항목을 Windows 마우스로 고른다. submenu(하위 메뉴, 항목)를 주면 이어서 고른다.

        InstantPopup 메뉴는 exec 안에서 열려 click()의 대기가 메뉴가 닫힐 때까지 끝나지 않으므로,
        메뉴가 보이면 타이머에서 항목을 누른다.
        """
        timers = []

        def pick(menu, text, rest):
            def run():
                if not popup_shown(menu):
                    return
                timer.stop()
                if menu is page.speed_menu:
                    probe('menu-open')
                item = next(action for action in menu.actions() if action.text() == text)
                ratio = menu.screen().devicePixelRatio()
                center = menu.mapToGlobal(menu.actionGeometry(item).center())
                user32.SetCursorPos(round(center.x() * ratio), round(center.y() * ratio))
                user32.mouse_event(0x0002, 0, 0, 0, 0)
                user32.mouse_event(0x0004, 0, 0, 0, 0)
                if rest:
                    pick(*rest[:2], rest[2:])

            timer = QTimer()
            timer.setInterval(50)
            timer.timeout.connect(run)
            timer.start()
            timers.append(timer)
            # 항목 클릭이 빗나가도 검사가 멈추지 않게 닫는다.
            QTimer.singleShot(8000, lambda: menu.isVisible() and menu.close())

        pick(menu, text, submenu)
        try:
            click(button)
            assert not any(timer.isActive() for timer in timers), f'{text}: 메뉴가 열리지 않음'
            assert not menu.isVisible(), f'{text}: 메뉴가 닫히지 않음'
        finally:
            for timer in timers:
                timer.stop()

    def choose_speed(text):
        """속도 목록은 재생 메뉴의 하위 메뉴다."""
        page.update_menu_actions()
        choose(page.menu_button, page.menu, page.speed_menu.title(), page.speed_menu, text)

    def menu_item(button):
        page.update_menu_actions()
        return page.button_actions[button].text()

    def when_open(menu, during):
        """키로 연 메뉴는 exec 안에서 열리므로, 메뉴가 보이면 타이머에서 during을 부른다. 돌려준 타이머를 잡아 둔다."""
        def run():
            if popup_shown(menu):
                timer.stop()
                during()

        timer = QTimer()
        timer.setInterval(50)
        timer.timeout.connect(run)
        timer.start()
        QTimer.singleShot(8000, lambda: menu.isVisible() and menu.close())
        return timer

    window.surface.setFocus()
    click(page.pause_button)
    wait(lambda: window.player.paused, '⏸ 단추로 일시정지')
    assert page.pause_button.icon_name == 'play' and page.pause_button.accessibleName() == '재생'
    assert window.surface.hasFocus(), '단추 클릭이 영상 초점을 가져감'
    passed('pause-button-click')
    press(0x0D)  # Enter: 초점이 영상에 남아 재생 키가 그대로 동작한다.
    wait(lambda: not window.player.paused, 'Enter로 재개')
    passed('playback-key-after-click')

    def tab_to_subtitles():
        for _ in range(20):
            if page.subtitles_button.hasFocus():
                return
            press(0x09)
        assert page.subtitles_button.hasFocus(), 'Tab으로 자막 메뉴 단추 초점'

    tab_to_subtitles()
    before = core.playback.position
    press(0x27, extended=True)  # →
    wait(lambda: core.playback.position >= before + 4, '단추 초점에서 → 탐색')
    # 머리 줄 '목록으로'와 같은 규칙: Enter는 초점과 관계없이 재생 명령, Space는 초점 단추 누르기.
    press(0x0D)
    wait(lambda: window.player.paused, '자막 단추 초점에서 Enter로 일시정지')
    assert window.player.playback_options()[1], 'Enter가 자막 단추를 눌렀다'
    # Space는 초점 단추를 눌러 자막 메뉴를 연다. 메뉴 안에서 '자막 표시'를 Enter로 고른다.
    def pick_subtitles():
        page.subtitle_menu.setActiveAction(page.subtitles_action)
        press(0x0D)

    opened = when_open(page.subtitle_menu, pick_subtitles)
    press(0x20)
    wait(lambda: not window.player.playback_options()[1], 'Space로 자막 메뉴 열어 자막 끄기')
    assert window.player.paused, 'Space가 재생 명령으로 갔다'
    opened.stop()
    # 메뉴를 닫으면 재생 키가 바로 동작하도록 영상으로 초점이 돌아간다.
    wait(window.surface.hasFocus, '자막 메뉴를 닫고 영상으로 초점 복귀')
    tab_to_subtitles()
    opened = when_open(page.subtitle_menu, pick_subtitles)
    press(0x20)
    wait(lambda: window.player.playback_options()[1], 'Space로 자막 메뉴 열어 자막 다시 켜기')
    opened.stop()
    press(0x0D)
    wait(lambda: not window.player.paused, 'Enter로 재개')
    passed('tab-focus-keys')
    window.surface.setFocus()

    choose(page.subtitles_button, page.subtitle_menu, page.subtitles_action.text())
    wait(lambda: not window.player.playback_options()[1], '자막 메뉴로 자막 끄기')
    assert not page.subtitles_button.isChecked() and page.subtitles_button.icon_name == 'captions-off'
    choose(page.subtitles_button, page.subtitle_menu, page.subtitles_action.text())
    wait(lambda: window.player.playback_options()[1], '자막 메뉴로 자막 켜기')
    passed('subtitles-button-click')

    choose(page.menu_button, page.menu, page.key_guide_action.text())
    wait(page.help_panel.isVisible, '메뉴의 키 안내로 열기')
    click(page.help_panel.close_button)
    wait(lambda: not page.help_panel.isVisible(), '닫기 단추로 키 안내 닫기')
    assert not page.key_guide_action.isChecked()
    passed('key-guide-mouse-close')

    window.surface.setFocus()
    video_id = core.playback.session.video_id
    # 하이라이트 단추는 재생 메뉴 항목으로 옮겼다.
    choose(page.menu_button, page.menu, menu_item(page.point_button))
    wait(lambda: len(core.highlights(video_id)) == 1, '재생 메뉴로 지점 하이라이트')
    # 저장은 메뉴 동작에서 끝나고 초점은 메뉴가 닫힌 뒤 다음 이벤트에서 돌아온다.
    wait(window.surface.hasFocus, '하이라이트 메뉴를 닫고 영상으로 초점 복귀')
    choose(page.menu_button, page.menu, menu_item(page.range_button))
    wait(lambda: core.open_highlight_start is not None, '재생 메뉴로 구간 시작')
    assert page.range_button.isChecked() and page.range_button.label == '구간 끝내기'
    settle(1200)
    choose(page.menu_button, page.menu, menu_item(page.range_button))
    wait(lambda: core.open_highlight_start is None, '재생 메뉴로 구간 끝내기')
    assert any(h.end is not None for h in core.highlights(video_id)), '구간 하이라이트 없음'
    assert not page.range_button.isChecked() and page.range_button.label == '구간 시작'
    passed('highlight-buttons-click')

    if args.trace_focus:
        page.speed_menu.aboutToShow.connect(lambda: probe('aboutToShow'))
        page.speed_menu.aboutToHide.connect(lambda: probe('aboutToHide'))
    try:
        probe('before')
        choose_speed('1.5×')
        probe('after')
        if args.trace_focus:
            settle(500)
            probe('after+500')
        wait(lambda: window.player.playback_options()[0] == 1.5, '속도 목록에서 1.5×')
        assert page.speed_button.label == '속도 1.5×'
        for _ in range(3):
            press(0x26, extended=True)  # ↑: 목록 밖 2.25×까지
        wait(lambda: window.player.playback_options()[0] == 2.25, '↑ 키로 2.25×')
        wait(lambda: page.speed_button.label == '속도 2.25×', '목록 밖 속도 표시')
        choose_speed('1×')
        wait(lambda: window.player.playback_options()[0] == 1, '속도 목록에서 1×')
        # 하위 메뉴와 부모 메뉴의 aboutToHide가 예약한 초점 복원까지 기다린다.
        wait(window.surface.hasFocus, '속도 목록 뒤 영상 초점')
        passed('speed-list-choose')
    except AssertionError:
        # 키가 닿지 않은 까닭(#359)을 가리게, 실패한 순간의 전경 창을 남긴다. 통과하면 아무것도 찍지 않는다.
        print(f'속도 목록 단계 실패 때 전경 창: {describe(trace_user32.GetForegroundWindow())}'
              f' (앱 창 {hex(int(window.winId()))})', flush=True)
        raise

    def settings_from_menu(name):
        choose(page.menu_button, page.menu, '설정 · Alt+S')
        wait(lambda: QApplication.activePopupWidget() is window.settings_menu, f'{name}: 재생 메뉴의 설정')
        press(0x1B)  # Esc: 설정 메뉴만 닫는다.
        wait(lambda: not window.settings_menu.isVisible(), f'{name}: 설정 메뉴 닫기')
        wait(window.surface.hasFocus, f'{name}: 설정 메뉴 뒤 영상 초점')
        assert core.playback.session is not None, f'{name}: 재생 세션'
        passed(name)

    settings_from_menu('playback-menu-settings-window')

    click(page.fullscreen_button)
    wait(window.isFullScreen, '⛶ 단추로 전체 화면')
    x, y = point(page.surface)
    user32.SetCursorPos(x - 30, y - 30)
    wait(page.bottom_bar.isVisible, '전체 화면 조작 줄 표시')
    settings_from_menu('playback-menu-settings-fullscreen')
    assert window.isFullScreen(), '설정 메뉴 뒤 전체 화면 유지'
    # 메뉴를 닫아도 포인터가 조작 줄 위에 있으면 줄은 유지된다. 영상 위로 옮겨 자동 숨김을 확인한다.
    x, y = point(page.surface)
    user32.SetCursorPos(x - 60, y - 60)
    wait(lambda: not page.bottom_bar.isVisible(), '전체 화면에서 마우스를 멈추면 조작 줄 자동 숨김')
    x, y = point(page.surface)
    user32.SetCursorPos(x + 30, y + 30)
    wait(page.bottom_bar.isVisible, '마우스 움직임으로 조작 줄 표시')
    assert page.list_button.isVisible() and fits(page), '전체 화면 조작 줄 배치'
    result['fullscreen_bar'] = {'width': page.controls.width(),
                                'minimum': page.controls.layout().minimumSize().width(),
                                'fullscreen_label': page.fullscreen_button.text()}
    click(page.fullscreen_button)
    wait(lambda: not window.isFullScreen(), '전체 화면 끄기 단추')
    assert core.playback.session is not None
    passed('fullscreen-off-button')

    press(0xDE)  # ': 전체 화면
    wait(window.isFullScreen, "' 키로 전체 화면")
    x, y = point(page.surface)
    user32.SetCursorPos(x + 60, y + 60)
    wait(page.bottom_bar.isVisible, '조작 줄 다시 표시')
    click(page.list_button)
    wait(lambda: core.playback.session is None, '목록으로 단추')
    # 세션이 끝난 뒤에도 웹이 준비·프레임 완료될 때까지 재생 화면을 앞에 둔다. 복귀가 끝난 뒤 확인한다.
    wait(lambda: not window.web_host.return_pending and window.pages.currentWidget() is window.web_host, '목록으로 웹 복귀')
    assert not window.isFullScreen() and window.pages.currentWidget() is window.web_host
    passed('fullscreen-list-button')
    real_reel(window, page, directory, click, press, passed)
    window.tray.quit()
    core.close()


def real_reel(window, page, directory, click, press, passed):
    """하이라이트 모아보기를 전체 화면에서 재생하며 모아보기 단추와 ⏮ ⏭를 Windows 마우스로 누른다."""
    from my_video_manager.adapters import FFmpegMediaReader
    core = window.core
    source = directory / '실창 조작 줄 2.mp4'
    subprocess.run([FFmpegMediaReader().ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=24',
                    '-t', '90', '-c:v', 'libx264', '-preset', 'ultrafast', '-y', str(source)], check=True)
    core.add_file(source)
    # 첫 영상(앞 검사의 하이라이트 포함)에 항목 둘을 더하고, 둘째 영상에 항목 하나를 둔다.
    # 검사 중 자동으로 다음 항목에 넘어가지 않게 40초 구간으로 둔다.
    videos = sorted(core.videos(), key=lambda v: v.title)
    for video, starts in zip(videos, ((10, 60), (10,))):
        core.switch_to(video.id)
        for start in starts:
            core.playback.report(start, seeked=True)
            core.execute_highlight_command(Command(CommandType.POINT_HIGHLIGHT))
            highlight = next(h for h in core.highlights(video.id) if h.start == start)
            core.update_highlight(highlight.id, start=start, end=start + 40, note='')
    core.end_playback()
    window.reel.start()
    wait(lambda: core.reel_playback is not None and core.playback.position > 10.5, '모아보기 재생 시작')
    index = lambda: core.reel_playback.index
    second_video_first = 1 + sum(1 for entry in core.reel_entries() if entry.highlight.video_id == videos[0].id)
    press(0xDE)  # ': 전체 화면
    wait(window.isFullScreen, '모아보기 전체 화면')

    offsets = iter(range(-60, 60, 7))

    def press_button(button, done, label):
        # 커서를 영상 위에서 움직여 숨은 조작 줄을 다시 보이게 한 뒤 누른다.
        center = page.surface.mapToGlobal(page.surface.rect().center())
        ratio = page.screen().devicePixelRatio()
        ctypes.windll.user32.SetCursorPos(round((center.x() + next(offsets)) * ratio), round(center.y() * ratio))
        wait(button.isVisible, f'{label}: 조작 줄 표시')
        click(button)
        wait(done, label)
        assert window.isFullScreen() and window.surface.hasFocus(), f'{label}: 전체 화면·영상 초점'

    press_button(page.reel_next_button, lambda: index() == 2, '⇥ 다음 항목')
    press_button(page.reel_previous_button, lambda: index() == 1, '⇤ 이전 항목')
    press_button(page.reel_repeat_button, lambda: core.reel_repeat and page.reel_repeat_button.isChecked(), '↻ 반복 켜기')
    press(0xDC)  # \: 키로 끄면 단추도 꺼진다.
    wait(lambda: not core.reel_repeat and not page.reel_repeat_button.isChecked(), '백슬래시 키로 반복 끄기')
    press_button(page.next_button, lambda: index() == second_video_first, '⏭ 다음 영상 첫 하이라이트')
    press_button(page.previous_button, lambda: index() == 1, '⏮ 이전 영상 첫 항목')
    passed('reel-buttons-fullscreen-click')
    press(0x1B)  # Esc: 전체 화면 끄기
    press(0x1B)  # Esc: 모아보기 목록
    wait(lambda: core.reel_playback is None, '모아보기 목록 복귀')
    assert all(button.isHidden() for button in page.reel_buttons)
    passed('reel-buttons-hidden-after-reel')


def main():
    args.output.mkdir(parents=True, exist_ok=True)
    app = QApplication([])
    directory = Path(tempfile.mkdtemp(prefix='playback-controls-'))
    result = {'mode': 'offscreen' if args.offscreen else 'real', 'passed': [], 'images': []}
    try:
        (offscreen if args.offscreen else real)(app, directory, result)
    finally:
        settle()
        shutil.rmtree(directory, ignore_errors=True)
    path = args.output / f'{result["mode"]}-result.json'
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
