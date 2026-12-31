"""트레이(작업 표시줄 알림 영역) 아이콘의 오른쪽 클릭 메뉴: 묶음·기본 항목·아이콘·오른쪽 칸."""
from types import SimpleNamespace

from PySide6.QtWidgets import QApplication

from my_video_manager.tray import queue_status
from test_emergency_hide_ui import app, window  # noqa: F401


def items(*states):
    return [SimpleNamespace(state=state) for state in states]


def test_queue_status_counts_unfinished_work_then_failures():
    assert queue_status(items()) == ""
    assert queue_status(items('completed', 'completed')) == ""
    assert queue_status(items('queued', 'transcribing', 'reading', 'translating', 'held', 'failed', 'completed')) == "5개 남음"
    assert queue_status(items('failed', 'completed', 'failed')) == "실패 2개"


def opened(window):
    menu = window.tray.icon.contextMenu()
    menu.aboutToShow.emit()
    return menu


def rows(menu):
    """보이는 항목을 위에서부터. 구분선은 '-'."""
    return ['-' if action.isSeparator() else action.text() for action in menu.actions() if action.isVisible()]


def test_menu_groups_window_actions_then_tasks_then_quit(window):
    menu = opened(window)
    assert rows(menu) == ["VideoCabinet 열기", "창 숨기기\tCtrl+Shift+H", '-',
                          "무작위 재생\tCtrl+Shift+R", "자막 대기열", '-', "완전 종료"]
    # 아이콘을 누를 때와 같은 '열기'가 굵은 기본 항목이고, 항목마다 아이콘이 있다.
    assert menu.defaultAction() is window.tray.open_action
    assert all(not action.icon().isNull() for action in menu.actions() if not action.isSeparator())


def test_hidden_window_drops_hide_item(window):
    window.close()
    QApplication.processEvents()
    assert not window.isVisible()
    assert rows(opened(window)) == ["VideoCabinet 열기", '-', "무작위 재생\tCtrl+Shift+R", "자막 대기열", '-', "완전 종료"]
    window.tray.open()
    QApplication.processEvents()
    assert "창 숨기기\tCtrl+Shift+H" in rows(opened(window))


def test_queue_item_shows_remaining_work_when_menu_opens(window, monkeypatch):
    monkeypatch.setattr(window.core, 'subtitle_queue_items', lambda: items('queued', 'transcribing', 'failed'))
    assert window.tray.queue_action.text() == "자막 대기열"
    opened(window)
    assert window.tray.queue_action.text() == "자막 대기열\t2개 남음"
    monkeypatch.setattr(window.core, 'subtitle_queue_items', lambda: items())
    opened(window)
    assert window.tray.queue_action.text() == "자막 대기열"
