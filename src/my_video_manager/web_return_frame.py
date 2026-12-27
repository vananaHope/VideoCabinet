"""가려진 웹 셸의 cleared FBO를 준비된 목록으로 취급하지 않는다."""

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtGui import QImage


def has_frame_content(image):
    """고정 머리글의 앱 이름과 오른쪽 키 안내가 모두 그려졌는지 확인한다."""
    # 고배율 창의 맨 끝 화소에 남을 수 있는 외곽선은 머리글에 포함하지 않는다.
    inside = image.rect().adjusted(2, 2, -2, -2)
    if inside.isEmpty():
        return False
    # 대화상자를 닫고 나면 왼쪽 위에 이전 창의 제목이 남고 나머지가 흰 프레임도 온다.
    # 머리글의 양 끝은 배경이 같고 두 곳 모두 글자나 아이콘이 있어야 한다.
    background = image.pixelColor(inside.topLeft())
    if image.pixelColor(inside.topRight()) != background:
        return False
    scale = image.devicePixelRatio()
    width = min(inside.width(), round(128 * scale))
    height = min(inside.height(), round(48 * scale))
    blank = QImage(width, height, image.format())
    blank.setDevicePixelRatio(scale)
    blank.fill(background)
    return (image.copy(inside.left(), inside.top(), width, height) != blank
            and image.copy(inside.right() - width + 1, inside.top(), width, height) != blank)


class WebReturnFrame(QObject):
    """Paint 처리 뒤 readback을 확인한다. 복귀 시간 상한은 웹 셸이 한 번만 정한다."""

    def __init__(self, parent, renderer, completed, *, ready=None):
        super().__init__(parent)
        self.renderer = renderer
        self.completed = completed
        self.ready = ready or has_frame_content
        self.queued = False
        self.image = QImage()
        self.retry = QTimer(self)
        self.retry.setSingleShot(True)
        self.retry.setInterval(80)
        self.retry.timeout.connect(self.request_paint)
        renderer.installEventFilter(self)
        renderer.destroyed.connect(self.finish)

    def request_paint(self):
        if self.completed is None or self.queued:
            return
        try:
            self.renderer.update()
        except RuntimeError:
            self.finish()

    def check(self):
        self.queued = False
        if self.completed is None:
            return
        self.retry.stop()
        try:
            image = self.renderer.grabFramebuffer()
            if self.ready(image):
                self.image = image
                self.finish()
            else:
                # 같은 빈 표면을 연달아 그려 읽으면 Chromium이 다음 화면을 만들 기회를 잃는다.
                # 새 Paint는 바로 확인하고, 그리기가 끊긴 경우에만 다시 요청한다.
                self.retry.start()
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
        self.retry.stop()
        try:
            self.renderer.removeEventFilter(self)
            self.renderer.destroyed.disconnect(self.finish)
        except RuntimeError:
            pass  # renderer의 destroyed 신호 안에서도 실패 복귀한다.
        self.deleteLater()
