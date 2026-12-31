"""재생 상태 표시: 키·단추 조작이 바꾼 상태를 플레이어 OSD 문구로 보낸다."""

from datetime import datetime, timezone

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication

from my_video_manager.core import AppCore
from my_video_manager.playback_page import SPEED_CHOICES
from my_video_manager.subtitles import TranscriberResult, TranscriptSegment
from my_video_manager.ui import MainWindow
from qt_wait import wait_for
from test_playback_page_ui import Player, app, click, click_video, key, window  # noqa: F401
from test_translation import Media, Transcriber, Translator, finish, source


def statuses(window):
    return [text for text, _ in window.player.statuses]


def test_status_lasts_one_and_a_half_seconds(window):
    key(window, Qt.Key.Key_Return)
    assert window.player.statuses == [("⏸ 일시정지", 1.5)]


def operate(window, method, pressed, button):
    """키 또는 조작 줄 단추로 같은 조작을 한 번 한다."""
    if method == "key":
        key(window, pressed)
        return
    control = getattr(window.playback_page, button)
    if isinstance(control, QAction):  # 자막 메뉴 항목은 메뉴에서 고른다.
        control.trigger()
        QApplication.processEvents()
    else:
        click(control)


def shown(*texts):
    return [(text, 1.5) for text in texts]


@pytest.mark.parametrize("method", ["key", "button"])
@pytest.mark.parametrize(("pressed", "button", "expected"), [
    (Qt.Key.Key_Return, "pause_button", ["⏸ 일시정지", "▶ 재생"]),
    (Qt.Key.Key_Slash, "subtitles_action", ["자막 꺼짐", "자막 켜짐"]),
    (Qt.Key.Key_Insert, "point_button", ["◆ 지점 하이라이트 추가"] * 2),
    (Qt.Key.Key_Delete, "range_button", ["【 구간 시작", "】 구간 끝"]),
])
def test_each_input_shows_both_state_changes(window, method, pressed, button, expected):
    window.player.positions = [(10, True)]
    operate(window, method, pressed, button)
    assert window.player.statuses == shown(expected[0])
    window.player.positions = [(20, False)]
    operate(window, method, pressed, button)
    assert window.player.statuses == shown(*expected)


def test_speed_key_and_speed_list_show_new_speed(window):
    key(window, Qt.Key.Key_Up)
    page = window.playback_page
    page.speed_menu.actions()[SPEED_CHOICES.index(0.5)].trigger()
    key(window, Qt.Key.Key_Down)
    assert statuses(window) == ["1.25×", "0.5×", "0.25×"]


def test_reel_repeat_key_outside_reel_has_no_status(window):
    key(window, Qt.Key.Key_Backslash)
    assert statuses(window) == []


@pytest.mark.parametrize("method", ["key", "button"])
def test_each_input_shows_reel_repeat_on_and_off(window, method):
    core = window.core
    for video in core.videos():
        core.switch_to(video.id)
        core.playback.report(10)
        core.execute_highlight_command(core.command_for_key("Insert"))
    window.reel.open()
    window.reel.start()
    window.sync_position()
    operate(window, method, Qt.Key.Key_Backslash, "reel_repeat_button")
    assert window.player.statuses == shown("모아보기 반복 켜짐")
    operate(window, method, Qt.Key.Key_Backslash, "reel_repeat_button")
    assert window.player.statuses == shown("모아보기 반복 켜짐", "모아보기 반복 꺼짐")


def test_video_click_shows_pause_and_resume(window):
    click_video(window)
    wait_for(lambda: window.player.paused)
    click_video(window)
    wait_for(lambda: not window.player.paused)
    assert window.player.statuses == shown("⏸ 일시정지", "▶ 재생")


def test_seek_and_video_moves_have_no_playback_status(window):
    key(window, Qt.Key.Key_Right)
    key(window, Qt.Key.Key_Home)
    key(window, Qt.Key.Key_PageDown)
    assert statuses(window) == []


def test_unavailable_subtitle_language_shows_notice_instead_of_status(window):
    page = window.playback_page
    key(window, Qt.Key.Key_Period)
    page.subtitle_language_action.trigger()
    QApplication.processEvents()
    assert statuses(window) == []
    assert "아직 없습니다" in page.message_label.text()


class SubtitlePlayer(Player):
    def set_subtitle(self, path):
        self.subtitle = path


class KoreanTranscriber(Transcriber):
    result = TranscriberResult("ko", tuple(TranscriptSegment(i, i + 1, f"줄 {i}") for i in range(3)), model="large-v3")


@pytest.fixture
def translated_window(request, tmp_path, app):
    """번역(외국어)이나 다듬은 자막(한국어)까지 만든 영상의 재생 창. 한국어는 다듬은 자막으로 시작한다."""
    transcriber = Transcriber() if request.param == "en" else KoreanTranscriber()
    core = AppCore(media=Media(), clock=lambda: datetime.now(timezone.utc),
                   database=tmp_path / "data/library.sqlite3",
                   transcriber=transcriber, translator=Translator())
    path = tmp_path / "lecture.mkv"
    path.write_text("lecture")
    core.add_file(path)
    video_id = core.videos()[0].id
    source(core, video_id)
    core.process_next_translation()
    finish(core)
    window = MainWindow(core, player_factory=SubtitlePlayer)
    window.show()
    window.activateWindow()
    app.processEvents()
    window.play(video_id)
    window.sync_position()
    app.processEvents()
    yield window
    window.tray.quit()
    window.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("method", ["key", "button"])
@pytest.mark.parametrize(("translated_window", "expected"), [
    ("en", ["번역 자막", "원어 자막"]),
    ("ko", ["원어 자막", "다듬은 자막"]),
], indirect=["translated_window"])
def test_each_input_shows_both_subtitle_languages(translated_window, expected, method):
    window = translated_window
    window.statusBar().clearMessage()
    operate(window, method, Qt.Key.Key_Period, "subtitle_language_action")
    assert window.player.statuses == shown(expected[0])
    operate(window, method, Qt.Key.Key_Period, "subtitle_language_action")
    assert window.player.statuses == shown(*expected)
    # 바뀐 자막 종류는 재생 상태 표시로만 보이고 안내 줄에는 남지 않는다.
    assert not window.playback_page.message_label.isVisible()


def assign_random_key(window, pressed="R"):
    """기본 키가 없는 무작위 이어 재생 켜기/끄기에 키를 지정한다."""
    from my_video_manager.core import Command, CommandType
    bindings = {row.command: row.keys for row in window.core.key_bindings()}
    bindings[Command(CommandType.TOGGLE_RANDOM_CONTINUOUS)] = (pressed,)
    window.core.save_key_bindings(bindings)
    window.refresh_key_help()


@pytest.mark.parametrize("method", ["key", "button"])
def test_each_input_toggles_random_continuous_with_status(window, method):
    assign_random_key(window)
    page = window.playback_page
    assert page.random_button.toolTip() == "무작위 이어 재생 켜기/끄기 · R"
    operate(window, method, Qt.Key.Key_R, "random_button")
    window.sync_position()
    assert window.core.random_continuous_enabled and page.random_button.isChecked()
    assert not page.random_scope_button.isHidden()
    operate(window, method, Qt.Key.Key_R, "random_button")
    window.sync_position()
    assert not window.core.random_continuous_enabled and not page.random_button.isChecked()
    assert window.player.statuses == shown("🔀 무작위 이어 재생 켜짐", "🔀 무작위 이어 재생 꺼짐")


def test_random_continuous_key_does_nothing_during_reel(window):
    assign_random_key(window)
    core = window.core
    for video in core.videos():
        core.switch_to(video.id)
        core.playback.report(10)
        core.execute_highlight_command(core.command_for_key("Insert"))
    window.reel.open()
    window.reel.start()
    window.sync_position()
    key(window, Qt.Key.Key_R)
    assert core.reel_playback is not None and not core.random_continuous_enabled
    assert window.playback_page.random_button.isHidden()
    assert statuses(window) == []
