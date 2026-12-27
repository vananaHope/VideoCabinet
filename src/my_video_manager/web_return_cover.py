"""GPU 웹 표면을 교체하는 동안 준비된 목록을 독립 raster 표면으로 표시한다."""

import ctypes
import sys

from PySide6.QtCore import QEvent, QObject, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QBackingStore, QPainter, QRegion, QSurface, QWindow
from PySide6.QtWidgets import QWidget

from .app_events import AppEventFilter


def wait_for_compositor():
    """표면을 제출한 뒤 Windows 데스크톱이 다음 화면을 합성할 때까지 기다린다."""
    if sys.platform == 'win32':
        try:
            ctypes.windll.dwmapi.DwmFlush()
        except (AttributeError, OSError):
            pass  # 합성기를 사용할 수 없으면 기존 raster flush까지만 보장한다.


class RasterWindow(QWindow):
    def __init__(self, owner):
        super().__init__(owner.window.windowHandle())
        self.owner = owner
        self.setObjectName('playback-return-cover')
        self.setSurfaceType(QSurface.SurfaceType.RasterSurface)
        self.setFlags(Qt.WindowType.SubWindow | Qt.WindowType.FramelessWindowHint
                      | Qt.WindowType.WindowTransparentForInput | Qt.WindowType.WindowDoesNotAcceptFocus)

    def exposeEvent(self, event):
        if self.isExposed():
            self.owner.paint()


class WebReturnCover(QObject):
    """raster flush → 웹 교체 → 다음 웹 프레임 → 주 창 갱신 순서를 보장한다.

    Qt의 처리 완료는 DWM의 per-window present 확인 신호가 아니다. 독립 raster
    표면이 그 사이 완성된 목록을 유지한다. expose/update가 없으면 상한으로 복귀한다.
    """

    presented = Signal()
    window_presented = Signal()

    def __init__(self, parent, image, commit, completed, *, timeout_ms=1500):
        super().__init__(parent)
        self.window = parent.window
        self.image = image
        self.commit_callback = commit
        self.completed = completed
        self.painted = False
        self.submitted = False
        self.web_frame_ready = False
        self.surface = RasterWindow(self)
        self.surface.setGeometry(self.window.rect())
        self.store = QBackingStore(self.surface)
        self.deadline = QTimer(self)
        self.deadline.setSingleShot(True)
        self.deadline.setInterval(timeout_ms)
        self.deadline.timeout.connect(self.finish)
        self.presented.connect(self.commit, Qt.ConnectionType.QueuedConnection)
        self.window_presented.connect(self.finish, Qt.ConnectionType.QueuedConnection)

    def start(self):
        self.app_filter = AppEventFilter(self)
        self.deadline.start()
        self.surface.show()
        self.surface.raise_()

    def paint(self):
        if self.completed is None:
            return
        try:
            self.store.resize(self.surface.size())
            region = QRegion(0, 0, self.surface.width(), self.surface.height())
            self.store.beginPaint(region)
            painter = QPainter(self.store.paintDevice())
            try:
                painter.drawImage(region.boundingRect(), self.image)
            finally:
                painter.end()
                self.store.endPaint()
            self.store.flush(region)
            if not self.painted:
                self.painted = True
                # flush 직후에 mpv를 숨기면 DWM이 덮개보다 배경을 먼저 보여 줄 수 있다.
                # 합성 중에도 UI 스레드는 새 입력·종료·제한 시간을 처리한다.
                QThreadPool.globalInstance().start(self._wait_for_presentation)
        except Exception:
            self.finish()

    def _wait_for_presentation(self, *, window=False):
        wait_for_compositor()
        try:
            (self.window_presented if window else self.presented).emit()
        except RuntimeError:
            pass  # 기다리는 동안 새 재생 또는 창 닫기로 덮개가 이미 파괴됐다.

    @Slot()
    def commit(self):
        callback, self.commit_callback = self.commit_callback, None
        if self.completed is None or callback is None:
            return
        try:
            callback()
            if self.completed is not None:
                self.submitted = True
                self.window.update()
        except Exception:
            self.finish()

    def eventFilter(self, watched, event):
        if self.completed is None:
            return False
        kind = event.type()
        if watched is self.window:
            if self.submitted and self.web_frame_ready and kind == QEvent.Type.UpdateRequest:
                self.submitted = False
                # 필터는 주 창을 그리기 전에 호출된다. 그린 뒤에도 DWM이 옛 재생
                # 표면을 보여 줄 수 있어 주 창의 합성까지 덮개를 유지한다.
                QTimer.singleShot(0, self._window_updated)
            elif kind in (QEvent.Type.Resize, QEvent.Type.Hide, QEvent.Type.Close):
                self.finish()
        if kind in (QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.Wheel):
            if isinstance(watched, QWidget) and watched.window() is self.window:
                # 새 입력은 정지 이미지를 보며 처리되지 않는다. 입력 자체는 소비하지 않는다.
                self.finish()
        return False

    def _window_updated(self):
        if self.completed is not None:
            QThreadPool.globalInstance().start(lambda: self._wait_for_presentation(window=True))

    def frame_ready(self):
        if self.completed is None or not self.submitted:
            return
        self.web_frame_ready = True
        self.window.update()

    @Slot()
    def finish(self):
        completed = self.completed
        if completed is None:
            return
        commit = self.commit_callback
        self.cancel()
        try:
            if commit is not None:
                commit()
        finally:
            completed()

    def cancel(self):
        if self.completed is None:
            return
        self.completed = None
        self.commit_callback = None
        self.deadline.stop()
        self.app_filter.stop()
        self.surface.hide()
        # QBackingStore는 QObject 자식이 아닌 Python 소유 객체다.
        # 마지막 Python 참조를 먼저 버리고 그 뒤 native 창의 삭제를 예약한다.
        self.store = None
        self.surface.deleteLater()
        self.deleteLater()
