from uuid import uuid4

from PySide6.QtCore import QObject, Qt, QTimer

from .web_dialogs_undo import TAG_UNDO_MS
from .web_json import encode
from .web_shell_data import HighlightUndoData


class HighlightUndo(QObject):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.identifier, self.highlight = '', None
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(TAG_UNDO_MS)
        self.timer.timeout.connect(self.clear)

    def offer(self, highlight):
        self.identifier, self.highlight = uuid4().hex, highlight
        self.timer.start()
        self.publish()

    def clear(self):
        self.timer.stop()
        self.identifier, self.highlight = '', None
        self.publish()

    def data(self) -> HighlightUndoData | None:
        if self.highlight is None:
            return None
        return HighlightUndoData(id=self.identifier, message='하이라이트를 저장했습니다.')

    def publish(self):
        self.host.bridge.shellHighlightUndoChanged.emit(encode(self.data()))

    def undo(self, identifier):
        if self.highlight is None or identifier != self.identifier:
            raise ValueError('되돌릴 수 있는 시간이 지났습니다.')
        removed = self.host.core.delete_highlight_if_unchanged(self.highlight)
        self.clear()
        self.host.window.statusBar().showMessage(
            '저장한 하이라이트를 지웠습니다.' if removed else '저장한 뒤에 바꾸거나 지운 하이라이트라 그대로 두었습니다.', 5000)
        if removed:
            self.host.highlights_changed()
