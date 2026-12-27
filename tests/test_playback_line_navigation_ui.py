"""재생 화면의 대사 이동·대사 반복 단추와 키(#447). 가짜 플레이어로 MainWindow를 띄운다."""
from datetime import datetime, timezone

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication

from my_video_manager.core import AppCore, Command, CommandType
from my_video_manager.ui import MainWindow, TransitionHold
from test_line_navigation import Transcriber
from test_playback_page_ui import Media, Player, app, click, key  # noqa: F401

CTRL = Qt.KeyboardModifier.ControlModifier


class EndingPlayer(Player):
    def __init__(self, surface):
        super().__init__(surface)
        self.eof = False

    def take_eof(self):
        eof, self.eof = self.eof, False
        return eof


@pytest.fixture
def window(tmp_path, app):  # noqa: F811
    core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc), transcriber=Transcriber(),
                   database=tmp_path / "data/library.sqlite3")
    for index in (1, 2):
        path = tmp_path / f"강의 {index:02}강.mkv"
        path.write_bytes(bytes([index]))
        core.add_file(path)
    first = core.videos()[0]
    core.request_subtitles(first.id, "en")
    core.process_next_subtitle()
    window = MainWindow(core, player_factory=EndingPlayer)
    window.show()
    window.activateWindow()
    app.processEvents()
    window.play(first.id)
    window.sync_position()
    app.processEvents()
    yield window
    window.tray.quit()
    window.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def play_to(window, position, *, seeked=False):
    window.player.positions = [(position, seeked)]
    window.sync_position()
    QApplication.processEvents()


def seeks(window):
    return [(round(position, 3), resume) for position, resume in window.player.seeks]


@pytest.mark.parametrize("method", ["key", "button"])
def test_key_and_button_move_to_the_next_and_previous_line(window, method):
    page = window.playback_page
    play_to(window, 16, seeked=True)
    if method == "key":
        key(window, Qt.Key.Key_Right, CTRL)
    else:
        click(page.line_next_button)
    assert seeks(window) == [(19.8, False)]
    assert window.player.statuses[-1] == ("다음 대사 ▶ 3/4", 1.5)
    play_to(window, 19.8, seeked=True)
    if method == "key":
        key(window, Qt.Key.Key_Left, CTRL)
    else:
        click(page.line_previous_button)
    assert seeks(window)[-1] == (14.8, False)
    assert window.player.statuses[-1] == ("◀ 이전 대사 2/4", 1.5)


def test_holding_next_keeps_moving_but_holding_repeat_does_not_flicker(window):
    page = window.playback_page
    play_to(window, 0, seeked=True)
    page.run_command(Command(CommandType.NEXT_LINE))
    play_to(window, 9.8, seeked=True)
    page.run_command(Command(CommandType.NEXT_LINE), repeated=True)
    assert seeks(window) == [(9.8, False), (14.8, False)]
    key(window, Qt.Key.Key_Down, CTRL)
    assert window.core.line_repeat is not None and page.line_repeat_button.isChecked()
    page.run_command(Command(CommandType.TOGGLE_LINE_REPEAT), repeated=True)
    assert window.core.line_repeat is not None and page.line_repeat_button.isChecked()


def test_repeat_button_loops_the_line_and_shows_its_state(window):
    page = window.playback_page
    play_to(window, 21, seeked=True)
    click(page.line_repeat_button)
    assert page.line_repeat_button.isChecked()
    assert page.line_repeat_button.accessibleName() == "대사 반복 켜짐"
    assert window.player.statuses[-1] == ("대사 반복 켜짐 3/4", 1.5)
    play_to(window, 25.3)
    assert seeks(window) == [(19.8, False)]
    play_to(window, 19.8, seeked=True)
    play_to(window, 70, seeked=True)  # 진행 막대로 다른 장면에 가면 반복이 꺼진다.
    assert not page.line_repeat_button.isChecked()
    assert window.player.statuses[-1] == ("대사 반복 꺼짐", 1.5)
    play_to(window, 80)
    assert seeks(window) == [(19.8, False)]


def test_repeat_wins_over_random_continuous_play_at_the_end_of_the_video(window):
    core = window.core
    first = core.playback.session.video_id
    core.set_random_continuous_enabled(True)
    play_to(window, 39, seeked=True)
    window.playback_page.run_command(Command(CommandType.NEXT_LINE))
    play_to(window, 39.8, seeked=True)
    window.playback_page.run_command(Command(CommandType.TOGGLE_LINE_REPEAT))  # 마지막 대사(40~42)를 반복한다.
    window.player.eof = True  # 반복 구간 끝에 닿기 전에 엔진이 영상 끝을 알렸다.
    play_to(window, 42)
    assert seeks(window)[-1] == (39.8, True)  # keep-open으로 멈춘 엔진을 다시 재생한다.
    QApplication.processEvents()
    assert core.playback.session.video_id == first and core.line_repeat is not None


def test_buttons_are_disabled_without_lines_and_in_the_reel(window):
    page, core = window.playback_page, window.core
    assert all(button.isEnabled() for button in page.line_buttons)
    assert page.line_next_button.toolTip().startswith("다음 대사 · Ctrl+")
    window.play(core.videos()[1].id)
    window.sync_position()
    page.refresh_details()
    assert not any(button.isEnabled() for button in page.line_buttons)
    assert page.line_next_button.toolTip().endswith("대사가 없습니다")
    key(window, Qt.Key.Key_Right, CTRL)
    assert window.player.seeks == [] and window.player.statuses[-1] == ("대사가 없습니다", 1.5)


def test_line_buttons_are_disabled_in_the_highlight_reel(window):
    page, core = window.playback_page, window.core
    play_to(window, 30, seeked=True)
    core.execute_highlight_command(Command(CommandType.POINT_HIGHLIGHT))
    window.reel.open()
    window.reel.start()
    window.sync_position()
    QApplication.processEvents()
    assert core.reel_playback is not None
    assert not any(button.isEnabled() for button in page.line_buttons)
    key(window, Qt.Key.Key_Right, CTRL)
    assert window.player.statuses[-1] == ("모아보기에서는 대사 이동을 쓸 수 없습니다", 1.5)


@pytest.mark.parametrize('next_position', [None, 25.5])
def test_repeat_waits_while_emergency_hide_holds_the_engine(window, next_position):
    play_to(window, 21, seeked=True)
    window.playback_page.run_command(Command(CommandType.TOGGLE_LINE_REPEAT))
    # 자동 폴링이 먼저 탐색한 뒤 가짜 엔진에서 탐색 전 위치를 다시 보내지 않도록 순서를 직접 정한다.
    window.position_timer.stop()
    window.player.paused = True
    window._hold = TransitionHold(window.player, window.core.playback.session)
    play_to(window, 25.3)
    assert window.player.seeks == [] and window.player.paused
    window.player.paused = False  # 사용자가 다시 재생했다.
    play_to(window, 25.4)
    if next_position is None:
        window.poll_position()  # 새 보고보다 타이머가 먼저 온 경우
    else:
        play_to(window, next_position)
    assert seeks(window) == [(19.8, False)]
    play_to(window, 19.8, seeked=True)
    window.poll_position()
    assert seeks(window) == [(19.8, False)]


def test_playback_menu_offers_the_line_commands_with_their_keys(window):
    # 대사 이동·반복은 조작 줄이 아니라 재생 메뉴에 있다. 메뉴 항목은 단추와 같은 상태·키를 보이고 같은 명령을 실행한다.
    page = window.playback_page
    key(window, Qt.Key.Key_Apostrophe)
    assert window.isFullScreen()
    page.reveal_bar()
    QApplication.processEvents()
    assert not any(button.isVisible() for button in page.line_buttons)
    page.update_menu_actions()
    actions = [page.button_actions[button] for button in page.line_buttons]
    assert all(action.isVisible() and action.isEnabled() for action in actions)
    assert [action.text().split("\t")[0] for action in actions] == ["이전 대사", "대사 반복", "다음 대사"]
    repeat = page.button_actions[page.line_repeat_button]
    assert repeat.isCheckable() and not repeat.isChecked()
    repeat.trigger()
    QApplication.processEvents()
    assert page.line_repeat_button.isChecked()
    page.update_menu_actions()
    assert repeat.isChecked()
