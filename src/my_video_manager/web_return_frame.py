"""가려진 웹 셸의 cleared FBO를 준비된 목록으로 취급하지 않는다."""

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtGui import QImage


def has_frame_content(image):
    """앱 이름이 항상 보이는 웹 셸의 왼쪽 위가 그려졌는지 확인한다."""
    if image.isNull():
        return False
    # 대화상자에서 돌아오면 원래 창 크기만 배경색이고 나머지는 흰 프레임도 온다.
    # 전체 화면을 단색과 비교하면 이 프레임이 통과하고 최대화 때 매번 큰 복사본도 필요하다.
    scale = image.devicePixelRatio()
    title = image.copy(0, 0, min(image.width(), round(128 * scale)), min(image.height(), round(48 * scale)))
    blank = QImage(title.size(), title.format())
    blank.setDevicePixelRatio(scale)
    blank.fill(title.pixelColor(0, 0))
    return title != blank


class WebReturnFrame(QObject):
    """Paint 처리 뒤 readback을 확인한다. 복귀 시간 상한은 웹 셸이 한 번만 정한다."""

    def __init__(self, parent, renderer, completed):
        super().__init__(parent)
        self.renderer = renderer
        self.completed = completed
        self.queued = False
        self.image = QImage()
        renderer.installEventFilter(self)
        renderer.destroyed.connect(self.finish)

    def check(self):
        self.queued = False
        if self.completed is None:
            return
        try:
            image = self.renderer.grabFramebuffer()
            if has_frame_content(image):
                self.image = image
                self.finish()
            else:
                self.renderer.update()
        except Exception:
            # WebChannel 호출이 끝난 뒤 발생한 렌더 실패도 덮개를 남기지 않는다.
            self.finish()

    def eventFilter(self, watched, event):
        if self.completed is not None and event.type() == QEvent.Type.Paint and not self.queued:
            self.queued = True
            # eventFilter는 paintEvent보다 먼저 호출된다. 처리 완료 후 확인한다.
            QTimer.singleShot(0, self.check)
        return False

    def finish(self, *_):
        completed = self.completed
        self.cancel()
        if completed is not None:
            completed(self.image)

    def cancel(self):
        if self.completed is None:
            return
        self.completed = None
        try:
            self.renderer.removeEventFilter(self)
            self.renderer.destroyed.disconnect(self.finish)
        except RuntimeError:
            pass  # renderer의 destroyed 신호 안에서도 실패 복귀한다.
        self.deleteLater()
