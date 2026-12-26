"""일괄 태그 부착 직후의 되돌리기. 제안 창을 닫아도 남은 시간 동안 셸 안내에서 이어진다."""
from dataclasses import dataclass
from uuid import uuid4

from PySide6.QtCore import QObject, Qt, QTimer

from .web_dialogs_data import TagUndoData

TAG_UNDO_MS = 8000


@dataclass(frozen=True)
class AttachedBatch:
    """한 번에 붙인 태그. video_ids는 그때 새로 붙은 영상뿐이다."""
    identifier: str
    tag_id: int
    video_ids: tuple[int, ...]


class TagUndo(QObject):
    """되돌릴 수 있는 마지막 일괄 부착 하나. 8초가 지나거나 다음 일괄 부착이 시작되면 사라진다."""

    def __init__(self, dialogs):
        super().__init__(dialogs)
        self.dialogs = dialogs
        self.batch = None
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.setInterval(TAG_UNDO_MS)
        self.timer.timeout.connect(self.expire)

    def offer(self, tag_id, video_ids):
        self.batch = AttachedBatch(uuid4().hex, tag_id, video_ids)
        self.timer.start()

    def clear(self):
        self.timer.stop()
        self.batch = None

    def expire(self):
        self.clear()
        self.dialogs.publish()

    def tag_deleted(self, tag_id):
        # 지운 태그의 번호는 새 태그가 다시 쓸 수 있다.
        if self.batch is not None and self.batch.tag_id == tag_id:
            self.clear()

    def data(self) -> TagUndoData | None:
        if self.batch is None:
            return None
        return TagUndoData(id=self.batch.identifier, message=f'{len(self.batch.video_ids)}편에 태그를 붙였습니다.')

    def undo(self, identifier):
        """떼는 데 실패하면 남은 시간 동안 다시 누를 수 있게 그대로 둔다."""
        dialogs, batch = self.dialogs, self.batch
        if batch is None or batch.identifier != identifier:
            raise ValueError('되돌릴 수 있는 시간이 지났습니다.')
        removed = dialogs.core.detach_tag_from_videos(batch.tag_id, batch.video_ids)
        self.clear()
        message = f'{len(removed)}편에서 태그를 다시 뗐습니다.'
        for frame in dialogs.stack:
            frame.batch_undone(batch)
        if dialogs.stack:
            dialogs.stack[-1].information = message
        else:
            dialogs.window.statusBar().showMessage(message, 5000)
        dialogs.window.library_page.refresh()
        dialogs.publish()
