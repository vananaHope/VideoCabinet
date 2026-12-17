"""재생 화면의 구간 반복(재생 메뉴 항목과 Ctrl+↑). 대사 이동 화면 테스트의 가짜 플레이어와 창을 쓴다."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from my_video_manager.core import Command, CommandType
from test_playback_line_navigation_ui import CTRL, play_to, seeks, window  # noqa: F401
from test_playback_page_ui import app, key  # noqa: F401

RANGE = Command(CommandType.RANGE_HIGHLIGHT)


def make_range(window, start, end):
    page = window.playback_page
    play_to(window, start, seeked=True)
    page.run_command(RANGE)
    play_to(window, end, seeked=True)
    page.run_command(RANGE)


def menu_entry(page):
    page.update_menu_actions()
    return page.button_actions[page.highlight_repeat_button]


def test_menu_item_turns_on_only_with_a_range_and_loops_it(window):
    page = window.playback_page
    action = menu_entry(page)
    assert action.text().split("\t")[0] == "구간 반복" and page.highlight_repeat_button.toolTip().startswith(
        "구간 반복 켜기/끄기 · Ctrl+")
    assert not action.isEnabled()  # 구간 하이라이트가 없다.
    make_range(window, 10, 20)
    action = menu_entry(page)
    assert action.isEnabled() and action.isCheckable() and not action.isChecked()
    play_to(window, 12, seeked=True)
    action.trigger()
    QApplication.processEvents()
    assert page.highlight_repeat_button.isChecked()
    assert page.highlight_repeat_button.accessibleName() == "구간 반복 켜짐"
    assert window.player.statuses[-1] == ("구간 반복 켜짐 1/1", 1.5)
    assert seeks(window) == []  # 구간 안에서 켜면 그 자리에서 이어 본다.
    play_to(window, 20)
    assert seeks(window) == [(10, False)]
    play_to(window, 10, seeked=True)
    play_to(window, 70, seeked=True)  # 진행 막대로 구간 밖에 가면 꺼진다.
    assert not page.highlight_repeat_button.isChecked()
    assert window.player.statuses[-1] == ("구간 반복 꺼짐", 1.5)
    play_to(window, 80)
    assert seeks(window) == [(10, False)]


def test_key_outside_a_range_jumps_to_the_nearest_range_and_holding_it_does_not_flicker(window):
    page = window.playback_page
    make_range(window, 10, 20)
    play_to(window, 30, seeked=True)
    key(window, Qt.Key.Key_Up, CTRL)
    assert seeks(window) == [(10, False)]
    assert page.highlight_repeat_button.isChecked()
    page.run_command(Command(CommandType.TOGGLE_HIGHLIGHT_REPEAT), repeated=True)
    assert window.core.highlight_repeat is not None and page.highlight_repeat_button.isChecked()


def test_late_restart_from_previous_seek_does_not_cancel_range_entry(window, monkeypatch):
    page, player = window.playback_page, window.player
    make_range(window, 10, 20)
    window.position_timer.stop()
    # 첫 동기화 직후 직전 탐색의 playback-restart가 도착한다.
    reports = iter([[(30, True)], [(31, True)]])
    take_positions = player.take_positions

    def take_with_late_restart():
        # mpv 어댑터는 새 탐색을 시작할 때 대기 중인 이전 보고를 버린다.
        return take_positions() if player.seeks else next(reports, [])

    monkeypatch.setattr(player, "take_positions", take_with_late_restart)
    key(window, Qt.Key.Key_Up, CTRL)
    assert seeks(window) == [(10, False)]
    assert menu_entry(page).isChecked()
    assert player.statuses[-1] == ("구간 반복 켜짐 1/1", 1.5)
    play_to(window, 10, seeked=True)
    play_to(window, 20)
    assert seeks(window) == [(10, False), (10, False)]


def test_focused_highlights_list_navigates_with_arrows_and_runs_ctrl_up(window):
    page = window.playback_page
    make_range(window, 10, 20)
    make_range(window, 40, 50)
    play_to(window, 12, seeked=True)
    highlights = page.highlights_panel.list
    highlights.setFocus()
    highlights.setCurrentRow(0)
    key(window, Qt.Key.Key_Down)
    assert highlights.currentRow() == 1
    key(window, Qt.Key.Key_Up)
    assert highlights.currentRow() == 0
    assert highlights.hasFocus() and not window.player.commands
    key(window, Qt.Key.Key_Up, CTRL)
    assert menu_entry(page).isChecked()
    play_to(window, 20)
    assert seeks(window) == [(10, False)]


def test_line_repeat_and_range_repeat_turn_each_other_off(window):
    page = window.playback_page
    make_range(window, 10, 25)
    play_to(window, 21, seeked=True)
    key(window, Qt.Key.Key_Up, CTRL)
    assert page.highlight_repeat_button.isChecked()
    key(window, Qt.Key.Key_Down, CTRL)
    assert page.line_repeat_button.isChecked() and not page.highlight_repeat_button.isChecked()
    key(window, Qt.Key.Key_Up, CTRL)
    assert page.highlight_repeat_button.isChecked() and not page.line_repeat_button.isChecked()


def test_deleting_the_last_range_disables_the_menu_item(window):
    page, core = window.playback_page, window.core
    make_range(window, 10, 20)
    assert menu_entry(page).isEnabled()
    video_id = core.playback.session.video_id
    for highlight in core.highlights(video_id):
        core.delete_highlight(highlight.id)
    window.refresh_highlights()
    assert not menu_entry(page).isEnabled()
    assert page.highlight_repeat_button.toolTip().endswith("구간 하이라이트가 없습니다")
