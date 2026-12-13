"""재생 조작 줄의 음량 단추와 그 팝업(음량 막대·음소거·음량 평준화·음성 트랙 목록)."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QRadioButton,
    QSlider,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from .audio import MAX_VOLUME, MIN_VOLUME
from .theme import PLAYBACK_COLORS, set_tabular_numbers, set_type_role

NO_AUDIO = "음성 없음"


def volume_labels(volume, muted):
    """(넓을 때 글자, 좁을 때 글자, 접근성 이름). 단추 앞의 스피커 모양은 아이콘(volume_icon)이다.

    좁을 때는 아이콘만 남긴다. 숫자까지 남기면 1100 폭의 가장 넓은 줄(무작위 범위를 켠 창 모드)이 넘친다.
    지금 음량은 툴팁·접근성 이름과 바꿀 때의 재생 상태 표시로 알 수 있다.
    """
    if muted:
        return "음소거", "", "음량 음소거"
    return f"{volume}%", "", f"음량 {volume}%"


def volume_icon(volume, muted):
    """음량 단추의 lucide 아이콘 이름. 음소거·0은 x, 절반 아래는 소리 한 줄, 나머지는 두 줄이다."""
    if muted or volume <= 0:
        return "volume-x"
    return "volume-1" if volume < 50 else "volume-2"


class AudioPanel(QWidget):
    """음량 팝업의 내용. 바꾼 값은 신호로만 알리고, 상태는 show_state로 받는다."""

    volume_changed = Signal(int)
    mute_toggled = Signal(bool)
    normalization_toggled = Signal(bool)
    track_chosen = Signal(object)

    def __init__(self):
        super().__init__()
        self.setObjectName("audioPanel")
        self.setStyleSheet(f"QWidget {{ background: {PLAYBACK_COLORS['popover']}; }}")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 10)
        row = QHBoxLayout()
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(MIN_VOLUME, MAX_VOLUME)
        self.slider.setSingleStep(1)
        self.slider.setPageStep(5)
        self.slider.setMinimumWidth(160)
        self.slider.setAccessibleName("음량")
        self.slider.valueChanged.connect(self._volume_moved)
        row.addWidget(self.slider, 1)
        self.value_label = QLabel()
        set_tabular_numbers(self.value_label)
        self.value_label.setMinimumWidth(self.value_label.fontMetrics().horizontalAdvance("100%"))
        row.addWidget(self.value_label)
        layout.addLayout(row)
        self.mute_box = QCheckBox("음소거")
        self.mute_box.toggled.connect(self.mute_toggled)
        layout.addWidget(self.mute_box)
        self.normalization_box = QCheckBox("음량 평준화")
        self.normalization_box.setToolTip("영상마다, 장면마다 다른 소리 크기를 실시간으로 비슷하게 맞춥니다.")
        self.normalization_box.toggled.connect(self.normalization_toggled)
        layout.addWidget(self.normalization_box)
        self.tracks_title = QLabel("음성 트랙")
        set_type_role(self.tracks_title, "body")
        layout.addWidget(self.tracks_title)
        self.tracks_box = QWidget()
        self.tracks_layout = QVBoxLayout(self.tracks_box)
        self.tracks_layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.tracks_box)
        self.track_group = QButtonGroup(self)
        self.track_group.setExclusive(True)
        self.track_buttons = []
        self.no_audio_label = QLabel(NO_AUDIO)
        self.no_audio_label.setProperty("playbackRole", "muted")
        layout.addWidget(self.no_audio_label)

    def _volume_moved(self, value):
        self.value_label.setText(f"{value}%")
        self.volume_changed.emit(value)

    def show_muted(self, muted):
        self.mute_box.blockSignals(True)
        self.mute_box.setChecked(muted)
        self.mute_box.blockSignals(False)

    def show_state(self, volume, muted, normalization, tracks):
        """지금 상태를 그린다. 그리는 동안은 신호를 보내지 않는다. 트랙이 하나면 목록을 숨긴다."""
        for widget in (self.slider, self.mute_box, self.normalization_box):
            widget.blockSignals(True)
        self.slider.setValue(volume)
        self.value_label.setText(f"{volume}%")
        self.mute_box.setChecked(muted)
        self.normalization_box.setChecked(normalization)
        for widget in (self.slider, self.mute_box, self.normalization_box):
            widget.blockSignals(False)
        for button in self.track_buttons:
            self.track_group.removeButton(button)
            button.deleteLater()
        self.track_buttons = []
        for track in tracks if len(tracks) > 1 else ():
            button = QRadioButton(track.label)
            button.setChecked(track.selected)
            button.clicked.connect(lambda checked=False, value=track: self.track_chosen.emit(value))
            self.track_group.addButton(button)
            self.tracks_layout.addWidget(button)
            self.track_buttons.append(button)
        self.tracks_title.setVisible(len(tracks) > 1)
        self.tracks_box.setVisible(len(tracks) > 1)
        self.no_audio_label.setVisible(not tracks)
        self.adjustSize()


def audio_menu(button, panel):
    """단추 아래에 여는 음량 팝업. 긴급 탈출 뒤 다시 여는 Qt 메뉴와 같은 경로를 쓰도록 QMenu다."""
    menu = QMenu(button)
    action = QWidgetAction(menu)
    action.setDefaultWidget(panel)
    menu.addAction(action)
    return menu
