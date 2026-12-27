"""앱 단축키, 재생 입력, 화면 전환에서 쓰는 이벤트 필터."""

import sys

from PySide6.QtCore import QEvent, QObject, Slot
from PySide6.QtWidgets import QApplication, QWidget


class AppEventFilter(QObject):
    """관찰자가 사라지면 Qt가 함께 제거한다. 일찍 끝나는 화면은 stop()으로 해제한다."""

    def __init__(self, observer):
        super().__init__(observer)
        app = QApplication.instance()
        if sys.platform != 'linux':
            app.installEventFilter(observer)
            return
        # Linux에서는 WebEngine 내부의 QQuick 객체가 Python으로 넘어오는 순간 PySide6가
        # 충돌한다. eventFilter 호출 전이라 그 안에서 걸러낼 수 없다.
        self.watch_widgets()
        app.focusChanged.connect(self._focus_changed)

    def watch_widgets(self):
        if sys.platform == 'linux':
            for widget in QApplication.allWidgets():
                widget.installEventFilter(self)

    @Slot(QWidget, QWidget)
    def _focus_changed(self, previous, current):
        # 설치 뒤에 열린 대화상자나 새 WebEngine 입력 위젯도 키를 받아야 한다.
        if current is not None:
            current.installEventFilter(self)
            current.window().installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.ChildPolished:
            event.child().installEventFilter(self)
        return self.parent().eventFilter(watched, event)

    def stop(self):
        app = QApplication.instance()
        if sys.platform == 'linux':
            app.focusChanged.disconnect(self._focus_changed)
            for widget in app.allWidgets():
                widget.removeEventFilter(self)
        else:
            app.removeEventFilter(self.parent())
        self.deleteLater()
