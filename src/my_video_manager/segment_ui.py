"""재생 화면의 오프닝·엔딩 건너뛰기 단추. 영상 위(진행 막대 바로 위 오른쪽)에 떠서 전체 화면에서 막대가 숨어도 보인다."""

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QPushButton, QWidget

from .theme import playback_font

# 영상 오른쪽 아래 모서리에서 띄우는 거리(px).
MARGIN = 16


class SegmentSkipButton(QPushButton):
    """구간 안에서만 보인다. 누르면 키와 같은 '오프닝·엔딩 건너뛰기' 명령을 실행한다(초점은 가져가지 않는다)."""

    def __init__(self, surface: QWidget):
        super().__init__(surface)
        # mpv가 그리는 네이티브 자식 창 위에 보이려면 이 단추도 네이티브 창이어야 한다.
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setObjectName("segmentSkip")
        self.setFont(playback_font())
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.skip = None
        self._keys = ""
        # 영상 아래쪽을 가리는 높이(전체 화면에서 영상 위에 뜬 조작 줄). 단추를 그만큼 올린다.
        self.bottom_inset = lambda: 0
        surface.installEventFilter(self)
        self.hide()

    def set_keys(self, keys: str) -> None:
        self._keys = keys
        self._describe()

    def show_skip(self, skip) -> None:
        """skip(코어의 SegmentSkip)이 있으면 그 종류의 단추를 보이고, 없으면 숨긴다."""
        if skip == self.skip:
            if skip is not None and not self.isVisible():
                self._place()
            return
        self.skip = skip
        if skip is None:
            self.hide()
            return
        self._describe()
        self._place()

    def _describe(self):
        if self.skip is None:
            return
        label = self.skip.button_label
        self.setText(f"{label} ⏭")
        self.setAccessibleName(label)
        self.setToolTip(f"{label} · {self._keys}" if self._keys else label)
        self.adjustSize()

    def reposition(self) -> None:
        """영상 아래쪽을 가리는 높이가 바뀌었을 때 보이는 단추를 다시 놓는다."""
        if self.isVisible():
            self._place()

    def _place(self):
        surface = self.parentWidget()
        self.adjustSize()
        bottom = surface.height() - self.bottom_inset()
        self.move(max(0, surface.width() - self.width() - MARGIN), max(0, bottom - self.height() - MARGIN))
        self.show()
        # 엔진마다 새로 만드는 mpv 자식 창보다 위에 둔다.
        self.raise_()

    def eventFilter(self, watched, event):
        if watched is self.parentWidget() and event.type() == QEvent.Type.Resize and self.isVisible():
            self._place()
        return super().eventFilter(watched, event)
