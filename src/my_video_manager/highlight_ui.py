"""하이라이트 표시와 편집. 도메인 변경은 AppCore 공개 API에 맡긴다."""

from time import monotonic

from collections.abc import Callable

from PySide6.QtCore import QEvent, QItemSelectionModel, QPoint, QPointF, QRect, QRectF, QSignalBlocker, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QLabel, QListWidget, QListWidgetItem, QVBoxLayout, QWidget,
    QStyledItemDelegate, QStyle, QSizePolicy,
)

from .highlights import nearest_highlight
from .theme import PLAYBACK_COLORS, playback_font, playback_pixels, set_type_role
from .time_display import clock, timestamp


HIGHLIGHT_FOLLOW_IDLE_SECONDS = 3.0
PROGRESS_MARGIN = 5
# 진행 막대(위)와 하이라이트 표시(아래)의 세로 자리. 위젯 높이는 30이다.
TRACK_TOP, TRACK_HEIGHT = 5, 4
# 재생 위치 손잡이. 쉴 때 반지름은 막대 좌우 여백과 같아 양 끝에서도 잘리지 않는다.
KNOB_RADIUS, KNOB_HOVER_RADIUS = PROGRESS_MARGIN, PROGRESS_MARGIN + 1
# 미리보기 상자와 진행 막대 위 끝 사이. 막대에 붙어 보이지 않게 조금 띄운다.
PREVIEW_GAP = 6


def progress_time(x: float, width: float, duration: float) -> float | None:
    """그려진 막대의 좌표를 영상 시각으로 바꾸고 양 끝에 고정한다."""
    if duration <= 0 or width <= 2 * PROGRESS_MARGIN:
        return None
    fraction = (x - PROGRESS_MARGIN) / (width - 2 * PROGRESS_MARGIN)
    return max(0.0, min(1.0, fraction)) * duration


class SeekPreviewPopup(QWidget):
    """진행 막대 미리보기: 장면 그림(있으면)과 시각. 포커스와 마우스를 가로채지 않는 떠 있는 창이다.

    조작 줄 단추와 같은 둥근 모서리의 상자로 그리고, 장면 그림도 모서리를 둥글게 잘라 상자 안에 맞춘다.
    모서리 바깥이 비치도록 창 배경은 투명하다.
    """

    PADDING = 6
    GAP = 4
    # 둥근 모서리. 조작 줄 단추(playback_stylesheet)와 같은 반지름이다.
    RADIUS = playback_pixels('layout', 'radius') // 2
    IMAGE_RADIUS = RADIUS - 2

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        font = playback_font()
        font.setWeight(QFont.Weight.Medium)
        self.setFont(font)
        self.text = ''
        self.image: QImage | None = None

    def show_preview(self, text: str, image: QImage | None):
        self.text, self.image = text, image if image is not None and not image.isNull() else None
        metrics = QFontMetrics(self.font())
        # 시각만 뜰 때는 글자 좌우에 조금 더 여백을 둬 알약 모양으로 보이게 한다.
        text_width, text_height = metrics.horizontalAdvance(self.text) + 4 * self.PADDING, metrics.height()
        if self.image is None:
            self.resize(text_width, text_height + 2 * self.PADDING)
        else:
            self.resize(max(text_width, self.image.width() + 2 * self.PADDING),
                        self.image.height() + self.GAP + text_height + 2 * self.PADDING)
        self.update()

    def paintEvent(self, event):
        c = PLAYBACK_COLORS
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(c['border']), 1))
        painter.setBrush(QColor(c['popover']))
        painter.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), self.RADIUS, self.RADIUS)
        top = self.PADDING
        if self.image is not None:
            target = QRectF((self.width() - self.image.width()) / 2, top, self.image.width(), self.image.height())
            clip = QPainterPath()
            clip.addRoundedRect(target, self.IMAGE_RADIUS, self.IMAGE_RADIUS)
            painter.save()
            painter.setClipPath(clip)
            painter.drawImage(target.topLeft(), self.image)
            painter.restore()
            top += self.image.height() + self.GAP
        painter.setPen(QColor(c['popover-foreground']))
        painter.drawText(QRect(0, top, self.width(), self.height() - top - self.PADDING),
                         Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter, self.text)


class HighlightProgress(QWidget):
    seek_requested = Signal(float)

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(30)
        self.setAccessibleName("재생 진행과 하이라이트 위치")
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.duration = 0
        self.position = 0
        self.highlights = ()
        self.open_start = None
        # 진행 막대 미리보기 공급자: 시각 → 장면 그림 또는 None. 없으면 시각만 보인다.
        self.preview_source: Callable[[float], QImage | None] | None = None
        self.preview = SeekPreviewPopup(self)
        self._preview_x = None
        self._drag_position = None
        self._press_position = None
        self._drag_moved = False
        self._hovered = False

    @property
    def dragging(self):
        return self._drag_position is not None

    @property
    def displayed_position(self):
        return self._drag_position if self.dragging else self.position

    def show_preview(self, x: float):
        """막대의 x 지점 미리보기를 막대 바로 위, x 가운데에 띄우고 좌우는 재생 화면 안으로 밀어 넣는다."""
        target = progress_time(x, self.width(), self.duration)
        if target is None:
            self.hide_preview()
            return
        # 드래그로 막대 밖에 나가도 양 끝에 고정한 지점을 가리킨다.
        x = max(PROGRESS_MARGIN, min(self.width() - PROGRESS_MARGIN, x))
        self._preview_x = x
        image = self.preview_source(target) if self.preview_source is not None else None
        self.preview.show_preview(clock(target), image)
        window = self.window()
        bounds = QRect(window.mapToGlobal(QPoint(0, 0)), window.size())
        anchor = self.mapToGlobal(QPoint(round(x), 0))
        left = max(bounds.left(), min(bounds.right() + 1 - self.preview.width(), anchor.x() - self.preview.width() // 2))
        self.preview.move(left, anchor.y() - self.preview.height() - PREVIEW_GAP)
        self.preview.show()
        self.preview.raise_()

    def refresh_preview(self):
        """새 장면이 준비되면 마우스를 움직이지 않아도 떠 있는 미리보기를 다시 그린다."""
        if self._preview_x is not None and self.preview.isVisible():
            self.show_preview(self._preview_x)

    def hide_preview(self):
        self._preview_x = None
        self.preview.hide()

    def cancel_drag(self):
        self._drag_position = self._press_position = None
        self._drag_moved = False
        self.hide_preview()
        self.update()

    def hideEvent(self, event):
        self.cancel_drag()
        super().hideEvent(event)

    def mousePressEvent(self, event):
        target = progress_time(event.position().x(), self.width(), self.duration)
        if event.button() != Qt.MouseButton.LeftButton or target is None:
            event.ignore()
            return
        # Qt는 누른 위젯에 마우스를 잡아 두므로 막대 밖 release도 전달된다.
        self._drag_position = self._press_position = target
        self.update()
        self.seek_requested.emit(target)
        event.accept()

    def mouseMoveEvent(self, event):
        target = progress_time(event.position().x(), self.width(), self.duration)
        if target is None:
            self.cancel_drag()
            return
        self.show_preview(event.position().x())
        if self.dragging:
            # 드래그 중에는 미리보기만 갱신한다. 엔진 탐색은 놓을 때 한 번 한다.
            self._drag_position = target
            self._drag_moved = self._drag_moved or target != self._press_position
            self.update()
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or not self.dragging:
            event.ignore()
            return
        target = progress_time(event.position().x(), self.width(), self.duration)
        start = self._press_position
        moved = self._drag_moved
        self.cancel_drag()
        if target is not None and (moved or target != start):
            self.seek_requested.emit(target)
        event.accept()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        if not self.dragging:
            self.hide_preview()
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        c = PLAYBACK_COLORS
        left, width = PROGRESS_MARGIN, max(1, self.width() - 2 * PROGRESS_MARGIN)
        track_center = TRACK_TOP + TRACK_HEIGHT / 2

        def bar(start, top, length, height, color):
            painter.setBrush(QColor(c[color]))
            painter.drawRoundedRect(QRectF(start, top, length, height), height / 2, height / 2)

        bar(left, TRACK_TOP, width, TRACK_HEIGHT, 'border')
        if self.duration <= 0:
            return

        def x(seconds):
            return left + round(width * max(0, min(1, seconds / self.duration)))

        # 위는 진행, 아래는 하이라이트: 짧은 구간도 재생 위치에 가리지 않는다.
        position = self.displayed_position
        if x(position) > left:
            bar(left, TRACK_TOP, max(TRACK_HEIGHT, x(position) - left), TRACK_HEIGHT, 'ring')
        for highlight in self.highlights:
            if highlight.end is None:
                bar(x(highlight.start) - 2, 16, 4, 10, 'highlight')
            else:
                bar(x(highlight.start), 18, max(3, x(highlight.end) - x(highlight.start)), 6, 'highlight-range')
        if self.open_start is not None:
            start, end = sorted((x(self.open_start), x(position)))
            bar(start, 18, max(3, end - start), 6, 'highlight-open')
        # 재생 위치 손잡이. 막대에 마우스를 올리거나 끄는 동안은 커져 잡을 수 있는 곳임을 알린다.
        radius = KNOB_HOVER_RADIUS if self._hovered or self.dragging else KNOB_RADIUS
        painter.setBrush(QColor(c['foreground']))
        painter.drawEllipse(QPointF(x(position), track_center), radius, radius)


class _PlaybackHighlightDelegate(QStyledItemDelegate):
    """시각과 한 줄 메모를 고정 높이로 그려 긴 메모도 영상 폭을 밀지 않는다."""

    def sizeHint(self, option, index):
        return QSize(0, playback_pixels('layout', 'spacing') * 18)

    def paint(self, painter, option, index):
        painter.save()
        c = PLAYBACK_COLORS
        nearest = bool(index.data(Qt.ItemDataRole.UserRole + 1))
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        painter.fillRect(option.rect, QColor(c['accent'] if selected else c['card']))
        if nearest:
            painter.fillRect(option.rect.left(), option.rect.top() + 8, 3,
                             option.rect.height() - 16, QColor(c['highlight']))
        rect = option.rect.adjusted(12, 8, -12, -8)
        painter.setFont(playback_font('text-xs'))
        painter.setPen(QColor(c['highlight'] if nearest else c['foreground']))
        text = index.data(Qt.ItemDataRole.DisplayRole).split('\n', 1)
        painter.drawText(rect.left(), rect.top() + 16, text[0])
        painter.setFont(playback_font())
        painter.setPen(QColor(c['muted-foreground']))
        note = ' '.join(text[1].split()) if len(text) > 1 else '메모 없음'
        painter.drawText(rect.left(), rect.top() + 40,
                         painter.fontMetrics().elidedText(note, Qt.TextElideMode.ElideRight, rect.width()))
        if option.state & QStyle.StateFlag.State_HasFocus:
            painter.setPen(QPen(QColor(c['ring']), 2))
            painter.drawRect(option.rect.adjusted(1, 1, -1, -1))
        painter.restore()


class PlaybackHighlights(QWidget):
    """현재 영상만 표시하는 읽기 전용 목록. 선택과 현재 위치 강조는 별개다."""

    activated = Signal(object)

    def __init__(self, *, clock=monotonic):
        super().__init__()
        self.setObjectName('playbackHighlights')
        self.setFixedWidth(280)
        self._highlights = ()
        self._nearest_id = None
        self._video_id = None
        self._clock = clock
        self._last_interaction = float('-inf')
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 12, 8, 8)
        self.heading = QLabel('하이라이트 · 0')
        set_type_role(self.heading, 'section-title')
        layout.addWidget(self.heading)
        self.empty = QLabel('아직 하이라이트가 없습니다.\nInsert로 지금 순간을 남겨 보세요.')
        self.empty.setWordWrap(True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.empty.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        self.empty.setProperty('playbackRole', 'muted')
        set_type_role(self.empty, 'body')
        layout.addWidget(self.empty)
        self.list = QListWidget()
        self.list.setAccessibleName('현재 영상의 하이라이트 시각과 메모')
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setUniformItemSizes(True)
        self.list.setItemDelegate(_PlaybackHighlightDelegate(self.list))
        self.list.itemClicked.connect(self.activate)
        self.list.itemSelectionChanged.connect(self.record_interaction)
        scrollbar = self.list.verticalScrollBar()
        scrollbar.sliderMoved.connect(self.record_interaction)
        scrollbar.sliderPressed.connect(self.record_interaction)
        scrollbar.sliderReleased.connect(self.record_interaction)
        scrollbar.actionTriggered.connect(self.record_interaction)
        for widget in (self.list, self.list.viewport(), scrollbar):
            widget.installEventFilter(self)
        layout.addWidget(self.list, 1)
        self.hint = QLabel('클릭 / Enter로 이동 · 노랑은 가까운 항목')
        self.hint.setWordWrap(True)
        self.hint.setProperty('playbackRole', 'muted')
        set_type_role(self.hint, 'body')
        layout.addWidget(self.hint)

    def activate(self, item):
        if item is not None:
            self.activated.emit(item.data(Qt.ItemDataRole.UserRole))

    def record_interaction(self, *_):
        self._last_interaction = self._clock()

    def follow_nearest(self):
        if (not self.isVisible() or self.list.verticalScrollBar().isSliderDown()
                or self._clock() - self._last_interaction < HIGHLIGHT_FOLLOW_IDLE_SECONDS):
            return
        for row in range(self.list.count()):
            item = self.list.item(row)
            if item.data(Qt.ItemDataRole.UserRole).id == self._nearest_id:
                self.list.scrollToItem(item, QListWidget.ScrollHint.EnsureVisible)
                break

    def showEvent(self, event):
        super().showEvent(event)
        self.list.doItemsLayout()
        self.follow_nearest()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Wheel, QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress):
            self.record_interaction()
        return super().eventFilter(watched, event)

    def show_highlights(self, highlights, position, *, video_id):
        highlights = tuple(highlights)
        video_changed = video_id != self._video_id
        content_changed = video_changed or highlights != self._highlights
        if content_changed:
            selected = self.list.currentItem()
            selected_id = selected.data(Qt.ItemDataRole.UserRole).id if selected and not video_changed else None
            was_selected = selected is not None and selected.isSelected()
            scroll = self.list.verticalScrollBar().value() if not video_changed else 0
            self._video_id = video_id
            self._highlights = highlights
            if video_changed:
                self._last_interaction = float('-inf')
            # 데이터 갱신으로 선택을 복원하는 것은 사용자 조작이 아니다.
            with QSignalBlocker(self.list):
                self.list.clear()
                for highlight in highlights:
                    times = clock(highlight.start)
                    times += (' – ' + clock(highlight.end)
                              if highlight.end is not None else ' · 지점')
                    note = highlight.note.text if highlight.note else '메모 없음'
                    item = QListWidgetItem(times + '\n' + note)
                    item.setToolTip(timestamp(highlight.start) + '\n' + note)
                    item.setData(Qt.ItemDataRole.UserRole, highlight)
                    self.list.addItem(item)
                    if highlight.id == selected_id:
                        self.list.setCurrentItem(item, QItemSelectionModel.SelectionFlag.ClearAndSelect
                                                 if was_selected else QItemSelectionModel.SelectionFlag.NoUpdate)
            # 선택 복원 중 계산된 임시 스크롤 범위에 복원값이 잘리지 않게 한다.
            self.list.doItemsLayout()
            self.list.verticalScrollBar().setValue(scroll)
        self.heading.setText(f'하이라이트 · {len(highlights)}')
        self.empty.setVisible(not highlights)
        self.list.setVisible(bool(highlights))
        self.hint.setVisible(bool(highlights))
        nearest = nearest_highlight(highlights, position)
        nearest_id = nearest.id if nearest else None
        nearest_changed = nearest_id != self._nearest_id
        if content_changed or nearest_changed:
            self._nearest_id = nearest_id
            for row in range(self.list.count()):
                item = self.list.item(row)
                active = item.data(Qt.ItemDataRole.UserRole).id == nearest_id
                item.setData(Qt.ItemDataRole.UserRole + 1, active)
                item.setData(Qt.ItemDataRole.AccessibleTextRole,
                             ('현재 위치와 가까움 · ' if active else '') + item.text())
            self.list.viewport().update()
            if video_changed or (nearest_changed and not content_changed):
                self.follow_nearest()
