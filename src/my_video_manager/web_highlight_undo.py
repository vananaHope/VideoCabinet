from uuid import uuid4

from PySide6.QtCore import QObject, QTimer

from .web_dialogs_undo import UNDO_MS
from .web_json import encode
from .web_shell_data import HighlightUndoData

EXPIRY_CHECK_MS = 100


class HighlightUndo(QObject):
    def __init__(self, host):
        super().__init__(host)
        self.host = host
        self.identifier, self.highlight, self.expires = '', None, 0.0
        self.timer = QTimer(self)
        self.timer.setInterval(EXPIRY_CHECK_MS)
        self.timer.timeout.connect(self.expire)

    def offer(self, highlight):
        self.identifier, self.highlight = uuid4().hex, highlight
        self.expires = self.host.window.monotonic() + UNDO_MS / 1000
        self.timer.start()
        self.publish()

    def clear(self):
        self.timer.stop()
        self.identifier, self.highlight = '', None
        self.publish()

    def expired(self):
        return self.host.window.monotonic() >= self.expires

    def expire(self):
        if self.expired():
            self.clear()

    def data(self) -> HighlightUndoData | None:
        if self.highlight is None or self.expired():
            return None
        return HighlightUndoData(id=self.identifier, message='하이라이트를 저장했습니다.')

    def publish(self):
        self.host.bridge.shellHighlightUndoChanged.emit(encode(self.data()))

    def undo(self, identifier):
        if self.highlight is not None:
            self.expire()
        if self.highlight is None or identifier != self.identifier:
            raise ValueError('되돌릴 수 있는 시간이 지났습니다.')
        removed = self.host.core.delete_highlight_if_unchanged(self.highlight)
        self.clear()
        self.host.window.statusBar().showMessage(
            '저장한 하이라이트를 지웠습니다.' if removed else '저장한 뒤에 바꾸거나 지운 하이라이트라 그대로 두었습니다.', 5000)
        if removed:
            self.host.noteless_highlight_changed()
