"""미리보는 중에 저장한 하이라이트의 되돌리기. 미리보기를 닫거나 탭을 옮겨도 남은 시간 동안 셸 안내에서 이어진다."""
from uuid import uuid4

from PySide6.QtCore import QObject, Qt, QTimer

from .web_dialogs_undo import TAG_UNDO_MS
from .web_json import encode
from .web_shell_data import HighlightUndoData


class HighlightUndo(QObject):
    """되돌릴 수 있는 마지막 저장 하나. 8초가 지나거나 다음 하이라이트를 저장하면 앞의 것은 되돌릴 수 없다."""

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
        """지우는 데 실패하면 남은 시간 동안 다시 누를 수 있게 그대로 둔다."""
        if self.highlight is None or identifier != self.identifier:
            raise ValueError('되돌릴 수 있는 시간이 지났습니다.')
        removed = self.host.core.undo_highlight(self.highlight)
        self.clear()
        self.host.window.statusBar().showMessage(
            '저장한 하이라이트를 지웠습니다.' if removed else '저장한 뒤에 바꾸거나 지운 하이라이트라 그대로 두었습니다.', 5000)
        if removed:
            self.host.highlights_changed()
