"""재생 화면의 오프닝·엔딩 건너뛰기 단추와 키(#442). 가짜 플레이어로 MainWindow를 띄운다."""
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from my_video_manager.core import CommandType
from my_video_manager.random_continuous_play import RandomPlayScope
from my_video_manager.segments import SegmentKind
from test_playback_page_ui import app, click, key, window  # noqa: F401

OPENING, ENDING = SegmentKind.OPENING, SegmentKind.ENDING


def play_to(window, position, *, seeked=False):
    window.player.positions = [(position, seeked)]
    window.sync_position()
    QApplication.processEvents()


def mark(window, kind, start, end):
    core = window.core
    core.set_segment(core.playback.session.video_id, kind, start, end)


def test_button_is_shown_only_inside_a_segment(window):
    page = window.playback_page
    mark(window, OPENING, 10, 40)
    play_to(window, 5)
    assert not page.segment_button.isVisible()
    play_to(window, 12)
    assert page.segment_button.isVisible()
    assert page.segment_button.accessibleName() == "오프닝 건너뛰기"
    assert page.segment_button.toolTip() == "오프닝 건너뛰기 · S"
    # 진행 막대 바로 위 오른쪽(영상 오른쪽 아래)에 뜬다.
    surface = page.surface.rect()
    geometry = page.segment_button.geometry()
    assert surface.contains(geometry) and geometry.right() > surface.center().x() and geometry.bottom() > surface.center().y()
    play_to(window, 41)
    assert not page.segment_button.isVisible()
    mark(window, ENDING, 100, 110)
    play_to(window, 105)
    assert page.segment_button.isVisible() and page.segment_button.accessibleName() == "엔딩 건너뛰기"


def test_button_stays_visible_when_the_fullscreen_bar_hides(window):
    page = window.playback_page
    mark(window, OPENING, 10, 40)
    key(window, Qt.Key.Key_Apostrophe)
    assert window.isFullScreen() and not page.bottom_bar.isVisible()
    play_to(window, 20)
    assert page.segment_button.isVisible()
    page.reveal_bar()
    QApplication.processEvents()
    # 영상 위에 뜬 조작 줄에 가리지 않게 그 위로 올라간다.
    assert page.segment_button.geometry().bottom() < page.bottom_bar.geometry().top()
    # 보이는 동안 알림 줄로 조작 줄이 위로 늘어나도 따라 올라간다.
    page.show_error("재생 위치 확인 실패: 테스트")
    QApplication.processEvents()
    assert page.segment_button.geometry().bottom() < page.bottom_bar.geometry().top()
    page._error = ""
    page.show_notice("")
    QApplication.processEvents()
    page.hide_temporary_bar()
    assert not page.bottom_bar.isVisible() and page.segment_button.isVisible()
    assert page.segment_button.geometry().bottom() > page.surface.height() - page.bottom_bar.height()


@pytest.mark.parametrize("method", ["key", "button"])
def test_key_and_button_seek_to_the_segment_end_and_show_status(window, method):
    page = window.playback_page
    mark(window, OPENING, 10, 40)
    play_to(window, 20)
    # 가짜 플레이어는 넘어간 위치를 스스로 보고하지 않는다. 위치 타이머가 단언 전에 돌면 옛 위치로 단추를 다시 보인다.
    window.position_timer.stop()
    if method == "key":
        key(window, Qt.Key.Key_S)
    else:
        click(page.segment_button)
    assert window.player.seeks == [(40, False)]
    assert window.player.statuses == [("오프닝 건너뜀", 1.5)]
    assert not page.segment_button.isVisible()
    play_to(window, 40, seeked=True)
    assert not page.segment_button.isVisible()


def test_key_outside_a_segment_does_nothing(window):
    mark(window, OPENING, 10, 40)
    play_to(window, 50)
    key(window, Qt.Key.Key_S)
    assert window.player.seeks == [] and window.player.statuses == []
    assert window.player.commands == []


def test_remapped_key_runs_the_same_command(window):
    core = window.core
    bindings = {row.command: row.keys for row in core.key_bindings()}
    skip = next(command for command in bindings if command.kind == CommandType.SKIP_SEGMENT)
    bindings[skip] = ("F9",)
    core.save_key_bindings(bindings)
    window.refresh_key_help()
    mark(window, OPENING, 10, 40)
    play_to(window, 20)
    assert window.playback_page.segment_button.toolTip() == "오프닝 건너뛰기 · F9"
    key(window, Qt.Key.Key_S)
    assert window.player.seeks == []
    key(window, Qt.Key.Key_F9)
    assert window.player.seeks == [(40, False)]


@pytest.mark.parametrize("random", [False, True])
def test_ending_up_to_the_end_follows_the_end_of_video(window, random):
    core = window.core
    first, second = core.videos()
    if random:
        window.play(first.id, random_scope=RandomPlayScope())
        window.sync_position()
    session = core.playback.session
    mark(window, ENDING, 100, 120)
    play_to(window, 110)
    player = window.player
    key(window, Qt.Key.Key_S)
    QApplication.processEvents()
    assert player.seeks[-1] == (120, False)
    assert player.statuses == [("엔딩 건너뜀", 1.5)]
    if random:
        # 무작위 이어 재생이면 영상 끝처럼 다음 영상으로 넘어간다.
        assert core.playback.session is not session and core.playback.session.video_id == second.id
    else:
        # 꺼져 있으면 마지막 장면에서 멈춘다(엔진이 영상 끝에 머문다). 재생은 그대로다.
        assert core.playback.session is session


def test_reel_has_no_button_and_the_key_does_nothing(window):
    core = window.core
    video = core.videos()[0]
    mark(window, OPENING, 0, 60)
    play_to(window, 20)
    key(window, Qt.Key.Key_Insert)
    window.reel.open()
    window.reel.start()
    window.sync_position()
    play_to(window, 21)
    assert core.reel_playback is not None and core.reel_playback.video_id == video.id
    assert not window.playback_page.segment_button.isVisible()
    seeks = list(window.player.seeks)
    key(window, Qt.Key.Key_S)
    assert window.player.seeks == seeks


def test_playback_menu_opens_the_segment_dialog(window):
    page = window.playback_page
    assert "오프닝·엔딩 구간 정하기" in [action.text() for action in page.menu.actions()]


def test_auto_skip_seeks_shows_status_and_turns_the_button_into_undo(window):
    core, page, player = window.core, window.playback_page, window.player
    mark(window, OPENING, 10, 40)
    core.set_segment_auto_skip(core.playback.session.video_id, True)
    play_to(window, 5)
    play_to(window, 12)
    assert player.seeks == [(40, False)]
    assert player.statuses == [("오프닝 자동으로 건너뜀", 1.5)]
    play_to(window, 40, seeked=True)
    play_to(window, 41)
    assert page.segment_button.isVisible() and page.segment_button.accessibleName() == "오프닝 되돌리기"
    key(window, Qt.Key.Key_S)
    assert player.seeks[-1] == (10, False)
    assert player.statuses[-1] == ("오프닝 되돌림", 1.5)
    play_to(window, 10, seeked=True)
    play_to(window, 12)
    assert player.seeks[-1] == (10, False)  # 되돌린 구간은 다시 자동으로 넘기지 않는다.
    assert page.segment_button.accessibleName() == "오프닝 건너뛰기"


def test_auto_skip_waits_while_the_emergency_hold_is_on_and_never_resumes_playback(window):
    from my_video_manager.ui import TransitionHold
    core, player = window.core, window.player
    mark(window, OPENING, 10, 40)
    core.set_segment_auto_skip(core.playback.session.video_id, True)
    play_to(window, 5)
    player.paused = True
    window._hold = TransitionHold(player, core.playback.session)
    play_to(window, 12)
    assert player.seeks == [] and player.commands == [] and player.paused
    player.paused = False  # 사용자가 재개했다.
    play_to(window, 13)
    play_to(window, 14)
    assert player.seeks == [(40, False)] and player.commands == []
