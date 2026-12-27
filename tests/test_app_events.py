"""앱 입력 필터는 늦게 만들어진 위젯도 한 번씩만 관찰하고 종료 즉시 빠진다."""

import sys

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QLineEdit, QWidget

from my_video_manager.app_events import AppEventFilter
from qt_wait import wait_for


class Recorder(QObject):
    def __init__(self):
        super().__init__()
        self.seen = []

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.User:
            self.seen.append(watched)
        return False


def test_filter_tracks_widgets_and_stops_before_deferred_delete(qapp):
    root = QWidget()
    root.ensurePolished()
    other = QObject()
    observer = Recorder()
    events = AppEventFilter(observer)
    child = QLineEdit(root)
    child.ensurePolished()
    field = QLineEdit()
    try:
        # 새 최상위 창과 입력 위젯에 초점이 올 때 필터가 중복되면 안 된다.
        field.show()
        field.activateWindow()
        field.setFocus()
        wait_for(field.hasFocus)
        for target in (root, child, field, other):
            qapp.sendEvent(target, QEvent(QEvent.Type.User))
        # Linux에서는 WebEngine 내부 객체와 같은 비위젯을 Python으로 넘기지 않는다.
        assert observer.seen == ([root, child, field] if sys.platform == 'linux' else [root, child, field, other])

        # 시작 그림 뒤에 만든 주 창처럼 초점이 없는 창도 새로 등록한다.
        late = QWidget()
        events.watch_widgets()
        observer.seen.clear()
        for target in (late, field):
            qapp.sendEvent(target, QEvent(QEvent.Type.User))
        assert observer.seen == [late, field]

        events.stop()
        observer.seen.clear()
        for target in (root, child, field, late):
            qapp.sendEvent(target, QEvent(QEvent.Type.User))
        assert not observer.seen
    finally:
        field.close()
        root.deleteLater()
        field.deleteLater()
        observer.deleteLater()
