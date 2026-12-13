"""진행 막대의 좌표 경계와 마우스 입력, 진행 막대 미리보기 계약."""

import pytest
from PySide6.QtCore import QEvent, QPoint, QRect, Qt
from PySide6.QtGui import QColor, QImage, QRegion
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QVBoxLayout, QWidget

from my_video_manager.highlight_ui import HighlightProgress, progress_time
from my_video_manager.time_display import clock


@pytest.mark.parametrize('x,width,duration,expected', [
    (5, 110, 120, 0), (55, 110, 120, 60), (105, 110, 120, 120),
    (-100, 110, 120, 0), (500, 110, 120, 120), (5, 110, 0, None),
    (5, 110, -1, None), (5, 10, 120, None), (5, 0, 120, None),
])
def test_progress_time(x, width, duration, expected):
    assert progress_time(x, width, duration) == expected


@pytest.fixture
def screen(qapp):
    """재생 화면처럼 위에 영상 자리, 아래에 막대가 있는 창."""
    window = QWidget()
    window.resize(250, 300)  # 막대 칸 240px: 1초가 정확히 2px
    layout = QVBoxLayout(window)
    layout.setContentsMargins(0, 0, 0, 0)
    field = QLineEdit()
    layout.addWidget(field, 1, Qt.AlignmentFlag.AlignTop)
    widget = HighlightProgress()
    widget.setFixedHeight(30)
    widget.duration = 120
    layout.addWidget(widget)
    window.show()
    qapp.processEvents()
    field.setFocus()
    window.field = field
    yield window, widget
    window.close()
    window.deleteLater()


@pytest.fixture
def progress(screen):
    return screen[1]


class Previews:
    """가짜 공급자: 60초 이후에만 장면이 있다."""

    def __init__(self):
        self.asked = []

    def __call__(self, seconds):
        self.asked.append(seconds)
        if seconds < 60:
            return None
        picture = QImage(160, 90, QImage.Format.Format_RGB32)
        picture.fill(QColor('red'))
        return picture


def x_for(progress, seconds):
    return round(5 + (progress.width() - 10) * seconds / progress.duration)


def global_rect(widget):
    return QRect(widget.mapToGlobal(QPoint(0, 0)), widget.size())


def test_drag_previews_without_repeated_seeks_and_release_clamps(progress, qapp):
    seeks = []
    progress.seek_requested.connect(seeks.append)
    QTest.mousePress(progress, Qt.MouseButton.LeftButton, pos=QPoint(x_for(progress, 30), 7))
    assert seeks == [30]
    for seconds in (40, 55, 75, 90):
        QTest.mouseMove(progress, QPoint(x_for(progress, seconds), 7))
    QTest.mouseMove(progress, QPoint(progress.width() + 50, 7))
    assert progress.preview.isVisible() and progress.preview.text == clock(120)
    progress.position = 31  # 재생 위치 보고가 와도 드래그 미리보기를 덮지 않는다.
    assert progress.displayed_position == 120
    assert seeks == [30]
    QTest.mouseRelease(progress, Qt.MouseButton.LeftButton, pos=QPoint(-10, 7))
    assert seeks == [30, 0]
    assert not progress.dragging
    assert not progress.preview.isVisible()


def test_hover_and_click_and_unknown_duration(progress):
    seeks = []
    progress.seek_requested.connect(seeks.append)
    QTest.mouseMove(progress, QPoint(x_for(progress, 60), 7))
    assert progress.preview.isVisible() and progress.preview.text == clock(60)
    QTest.mouseClick(progress, Qt.MouseButton.LeftButton, pos=QPoint(x_for(progress, 60), 7))
    assert seeks == [60]
    progress.duration = 0
    QTest.mouseClick(progress, Qt.MouseButton.LeftButton, pos=QPoint(55, 7))
    QTest.mouseMove(progress, QPoint(55, 7))
    assert seeks == [60]
    assert not progress.dragging
    assert not progress.preview.isVisible()
    progress.duration = 120
    QTest.mouseClick(progress, Qt.MouseButton.RightButton, pos=QPoint(55, 7))
    assert seeks == [60]


def test_hidden_progress_cancels_drag(progress):
    seeks = []
    progress.seek_requested.connect(seeks.append)
    QTest.mousePress(progress, Qt.MouseButton.LeftButton, pos=QPoint(x_for(progress, 30), 7))
    progress.hide()
    assert not progress.preview.isVisible()
    progress.show()
    QTest.mouseRelease(progress, Qt.MouseButton.LeftButton, pos=QPoint(x_for(progress, 60), 7))
    assert seeks == [30]
    assert not progress.dragging


def test_preview_shows_frame_and_time_or_time_only(progress):
    progress.preview_source = previews = Previews()
    QTest.mouseMove(progress, QPoint(x_for(progress, 90), 7))
    preview = progress.preview
    assert preview.image is not None and preview.text == clock(90)
    assert preview.width() >= 160 and preview.height() > 90
    assert previews.asked[-1] == pytest.approx(90, abs=0.5)
    QTest.mouseMove(progress, QPoint(x_for(progress, 30), 7))
    assert preview.isVisible() and preview.image is None and preview.text == clock(30)
    assert preview.height() < 90


def rendered(widget):
    """창 배경 없이 위젯이 그린 것만 투명한 바탕에 옮긴다. 둥근 모서리 바깥은 투명하게 남는다."""
    image = QImage(widget.size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    widget.render(image, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    return image


@pytest.mark.parametrize('seconds', [30, 90])
def test_preview_is_a_rounded_box_with_the_frame_clipped_inside(progress, seconds):
    progress.preview_source = Previews()
    QTest.mouseMove(progress, QPoint(x_for(progress, seconds), 7))
    preview = progress.preview
    assert preview.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    image = rendered(preview)
    right, bottom = image.width() - 1, image.height() - 1
    # 네 모서리 바깥은 비치고, 상자 안쪽은 불투명하다.
    for x, y in ((0, 0), (right, 0), (0, bottom), (right, bottom)):
        assert image.pixelColor(x, y).alpha() == 0
    assert image.pixelColor(image.width() // 2, bottom - preview.PADDING).alpha() == 255
    if preview.image is not None:
        # 장면 그림도 모서리를 둥글게 잘라, 그림 귀퉁이에는 빨간 장면 대신 상자 바탕이 보인다.
        left = (image.width() - preview.image.width()) // 2
        corner = image.pixelColor(left, preview.PADDING)
        middle = image.pixelColor(image.width() // 2, preview.PADDING + 45)
        assert middle == QColor('red') and corner != QColor('red')


def test_preview_floats_above_the_bar_inside_the_screen(screen):
    window, progress = screen
    progress.preview_source = Previews()
    bar, bounds = global_rect(progress), global_rect(window)
    for seconds in (60, 0, 120):
        x = x_for(progress, seconds)
        QTest.mouseMove(progress, QPoint(x, 7))
        rect = global_rect(progress.preview)
        assert rect.bottom() < bar.top()
        assert bounds.left() <= rect.left() and rect.right() <= bounds.right()
        if seconds == 60:
            assert abs(rect.center().x() - progress.mapToGlobal(QPoint(x, 0)).x()) <= 1


def test_preview_hides_when_leaving_and_never_takes_focus(screen, qapp):
    window, progress = screen
    progress.preview_source = Previews()
    QTest.mouseMove(progress, QPoint(x_for(progress, 90), 7))
    qapp.processEvents()
    assert progress.preview.isVisible()
    assert QApplication.focusWidget() is window.field
    assert not progress.preview.isActiveWindow()
    assert progress.preview.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    QApplication.sendEvent(progress, QEvent(QEvent.Type.Leave))
    assert not progress.preview.isVisible()
    QTest.mouseMove(progress, QPoint(x_for(progress, 90), 7))
    window.hide()
    assert not progress.preview.isVisible()


def test_shown_preview_redraws_when_a_new_frame_arrives(progress):
    pictures = {}
    progress.preview_source = lambda seconds: pictures.get('frame')
    QTest.mouseMove(progress, QPoint(x_for(progress, 80), 7))
    assert progress.preview.isVisible() and progress.preview.image is None
    pictures['frame'] = QImage(160, 90, QImage.Format.Format_RGB32)
    progress.refresh_preview()
    assert progress.preview.isVisible() and progress.preview.image is not None
    assert progress.preview.text == clock(80)
    progress.hide_preview()
    progress.refresh_preview()
    assert not progress.preview.isVisible()
