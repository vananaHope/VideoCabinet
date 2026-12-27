"""영상 중심 재생 페이지. 창 상태는 셸, 도메인 상태는 AppCore가 소유한다."""

from dataclasses import replace
import math
import time
from types import SimpleNamespace

from PySide6.QtCore import QEvent, QPoint, Qt, QTimer
from PySide6.QtGui import QAction, QCursor
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMenu, QMessageBox,
    QPushButton, QSizePolicy, QToolButton, QVBoxLayout, QWidget,
)
from .app_events import AppEventFilter
from .audio import next_audio_track
from .audio_controls import AudioPanel, audio_menu, volume_icon, volume_labels
from .core import Command, CommandType
from .highlight_ui import HighlightProgress, PlaybackHighlights
from .onscreen_playback import OnScreenTranslationDisplay
from .playback_icons import ICON_SIZE, icon, icon_size
from .time_display import clock, timestamp
from .key_display import display_keys
from .qt_keys import key_name
from .playback_help import REEL_MEANINGS, PlaybackHelp
from .segment_ui import SegmentSkipButton
from .subtitle_delay import STEP as SUBTITLE_DELAY_STEP, delay_amount, delay_label
from .translation_kind import translation_task
from .theme import PLAYBACK_COLORS, playback_pixels, playback_stylesheet, playback_font, set_tabular_numbers, set_type_role
from .video_click import VideoClick, VideoClickJudge

# 속도 단추 목록. ↑/↓ 키는 이 목록과 관계없이 MIN~MAX_PLAYBACK_SPEED를 0.25씩 움직인다.
SPEED_CHOICES = (0.5, 0.75, 1, 1.25, 1.5, 1.75, 2)
# 조작 줄 위젯 사이 간격. 글자를 모두 줄여도 넘치면(최소 창의 전체 화면 모아보기 줄) 좁은 간격을 쓴다.
CONTROL_SPACING, TIGHT_CONTROL_SPACING = 8, 4
# 간격까지 좁혀도 넘칠 때 단추 안 좌우 여백을 줄여 단추마다 아끼는 폭(theme의 tightPadding 규칙과 같다).
TIGHT_PADDING_SAVING = 2 * playback_pixels("layout", "spacing")
# 묶음 구분선 높이. 단추 글자 높이쯤이라 단추보다 짧아 줄을 나누지 않고 묶음만 가른다.
DIVIDER_HEIGHT = 16
# QToolButton이 아이콘과 글자 사이에 두는 간격(QToolButton::sizeHint). 아이콘만 남길 때 아끼는 폭 계산에 쓴다.
ICON_TEXT_GAP = 4
# 재생 상태 표시가 영상 위에 머무는 시간(초).
STATUS_SECONDS = 1.5
# 화면 번역 자막이 없는 영상에서 켜기/끄기를 누를 때의 안내. 켬·끔은 바뀌지 않아 재생 상태 표시가 아니다.
NO_ONSCREEN_TRANSLATION = "이 영상에는 화면 번역 자막이 없습니다"
# 음성 트랙 바꾸기로 바뀔 트랙이 없을 때의 안내. 상태는 바뀌지 않지만 이유를 재생 상태 표시로 보인다.
ONE_AUDIO_TRACK, NO_AUDIO_TRACK = "음성 트랙이 하나뿐입니다", "이 영상에는 음성이 없습니다"
# 음량 키가 하나도 없을 때 음량 단추 휠의 한 칸.
DEFAULT_VOLUME_STEP = 5


def tool_button_menu_point(button, menu):
    """QToolButton이 자기 메뉴를 여는 자리(Qt positionMenu와 같은 규칙, 왼쪽에서 오른쪽 배치).

    아래에 들어갈 자리가 있으면 단추 아래, 없으면 단추 위에 열고, 가로는 화면 안으로 맞춘다.
    """
    size, rect = menu.sizeHint(), button.rect()
    screen = button.screen().availableGeometry()
    if button.mapToGlobal(QPoint(0, rect.bottom())).y() + size.height() <= screen.bottom():
        point = button.mapToGlobal(rect.bottomLeft())
    else:
        point = button.mapToGlobal(rect.topLeft() - QPoint(0, size.height()))
    return QPoint(max(screen.left(), min(point.x(), screen.right() - size.width())), point.y() + 1)


class CompactText:
    """조작 줄에서 좁은 창이면 짧은 글자(compact)로 바꿀 수 있는 위젯. fit_controls가 줄인다."""

    compact = False
    _labels = ("", "")
    _icon_name = None

    @property
    def label(self):
        """좁은 창에서 줄이기 전의 글자."""
        return self._labels[0]

    def compact_saving(self):
        """짧은 글자로 바꾸면 줄어드는 폭. 글자를 바꿔 보지 않고 계산한다.

        아이콘 단추가 아이콘만 남기면 아이콘과 글자 사이 간격과, QToolButton이 글자 양옆에 더하는 빈칸 폭도 함께 줄어든다
        (QToolButton::sizeHint). 이것을 빼고 재면 fit_controls가 줄였다 되돌렸다를 되풀이한다.
        """
        metrics = self.fontMetrics()
        if self._icon_name and self._labels[0] and not self._labels[1]:
            # QToolButton::sizeHint와 같은 식으로 잰다(글자 폭은 fontMetrics().size, 반올림까지 같게).
            text = metrics.size(Qt.TextFlag.TextShowMnemonic, self._labels[0]).width()
            return text + 2 * metrics.horizontalAdvance(' ') + ICON_TEXT_GAP
        saving = metrics.horizontalAdvance(self._labels[0]) - metrics.horizontalAdvance(self._labels[1])
        return max(0, saving)

    def set_label(self, text, compact=None):
        """compact를 빈 문자열로 주면 좁을 때 아이콘만 남는다(아이콘 단추)."""
        self._labels = (text, text if compact is None else compact)
        self._show_label()

    def set_compact(self, compact):
        self.compact = compact
        self._show_label()

    @property
    def icon_name(self):
        """글자 앞 lucide 아이콘 이름(없으면 None)."""
        return self._icon_name

    def set_icon(self, name):
        """글자 앞에 lucide 아이콘을 둔다. 글자가 비면(짧은 글자가 빈 문자열이면) 아이콘만 보인다."""
        if name == self._icon_name:
            return
        self._icon_name = name
        self.setIcon(icon(name))
        self.setIconSize(icon_size())
        self._show_label()

    def _show_label(self):
        text = self._labels[self.compact]
        if text != self.text():
            self.setText(text)
        if self._icon_name:
            style = (Qt.ToolButtonStyle.ToolButtonTextBesideIcon if text
                     else Qt.ToolButtonStyle.ToolButtonIconOnly)
            if self.toolButtonStyle() != style:
                self.setToolButtonStyle(style)


class ControlButton(CompactText, QToolButton):
    """조작 줄 단추. 마우스로 눌러도 초점을 가져가지 않아 영상의 키 입력이 그대로 이어진다.

    Tab으로만 초점을 받는다.
    """

    def __init__(self, text, name, icon_name=None):
        super().__init__()
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setAccessibleName(name)
        self._labels = (text, text)
        if icon_name:
            self.set_icon(icon_name)
        self.set_label(text)


class CompactLabel(CompactText, QLabel):
    pass


class GroupDivider(QFrame):
    """조작 줄의 묶음(재생·하이라이트·속도와 음량·자막) 사이 세로 구분선. 넘치면 fit_controls가 먼저 숨긴다."""

    def __init__(self):
        super().__init__()
        self.setObjectName("playbackDivider")
        self.setFixedSize(1, DIVIDER_HEIGHT)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)


class VolumeButton(ControlButton):
    """음량 단추. 휠 한 칸(120)마다 wheel_steps(위로 +1, 아래로 -1)를 부른다. 터치패드의 작은 굴림은 모은다."""

    def __init__(self, text, name, wheel_steps):
        super().__init__(text, name)
        self._wheel, self._wheel_steps = 0, wheel_steps

    def wheelEvent(self, event):
        self._wheel += event.angleDelta().y()
        steps = int(self._wheel / 120)
        if steps:
            self._wheel -= steps * 120
            self._wheel_steps(steps)
        event.accept()


class PlaybackPage(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.core, self.shell = window.core, window
        self.setStyleSheet(playback_stylesheet())
        self.setFont(playback_font())
        self.fullscreen = False
        self.highlights_expanded = True
        self._shown_session = None
        self._help_requested = False
        self._error = ""
        self._details = None
        self._subtitle_language = ("자막 없음", "없음")
        self._reel = False
        # 음성 트랙 바꾸기가 바꾼 트랙의 재생 상태 표시 문구.
        self._track_status = None
        self._volume_keys = ""
        # 음량 팝업의 트랙 목록을 그린 엔진과 재생 항목. 그 사이 영상이 바뀌었으면 목록의 트랙을 쓰지 않는다.
        self._audio_panel_source = None
        # 화면 자막 영역을 끄는 덮개. 정하는 동안만 있다.
        self.region_selector = None
        # 화면 번역 자막의 켬·끔과 지금 엔진에 그린 띠. 재생 화면을 떠나면(end_playback) 처음 상태로 돌아간다.
        self._onscreen = OnScreenTranslationDisplay()
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self.header = QWidget()
        self.header.setObjectName('playbackHeader')
        top = QHBoxLayout(self.header)
        top.setContentsMargins(8, 4, 8, 4)
        self.back_button = QPushButton("목록으로 · Esc")
        self.back_button.clicked.connect(window.back_to_list)
        top.addWidget(self.back_button)
        self.title_label = QLabel()
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        set_type_role(self.title_label, 'section-title')
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top.addWidget(self.title_label, 1)
        self.reel_label = QLabel()
        self.reel_label.setProperty('playbackRole', 'muted')
        set_type_role(self.reel_label, 'body')
        top.addWidget(self.reel_label)
        self.highlights_button = QPushButton()
        self.highlights_button.setCheckable(True)
        self.highlights_button.setChecked(True)
        self.highlights_button.clicked.connect(self.toggle_highlights)
        top.addWidget(self.highlights_button)
        self._layout.addWidget(self.header)
        content = QHBoxLayout()
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(0)
        self.surface = QWidget()
        self.surface.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        self.surface.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors)
        self.surface.setObjectName("videoSurface")
        self.surface.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.surface.setMouseTracking(True)
        content.addWidget(self.surface, 1)
        # 구간 안에서만 보이는 오프닝·엔딩 건너뛰기 단추. 영상 위에 떠서 전체 화면의 막대가 숨어도 보인다.
        self.segment_button = SegmentSkipButton(self.surface)
        # 전체 화면에서 조작 줄이 영상 위에 떠 있으면 단추를 그 위로 올린다.
        self.segment_button.bottom_inset = self._floating_bar_height
        self.segment_button.clicked.connect(lambda: self.press(Command(CommandType.SKIP_SEGMENT)))
        self.highlights_panel = PlaybackHighlights()
        self.highlights_panel.activated.connect(self.jump_highlight)
        content.addWidget(self.highlights_panel)
        self._layout.addLayout(content, 1)
        self.bottom_bar = QWidget()
        self.bottom_bar.setObjectName("playbackBar")
        # 창 모드와 전체 화면 모두 레이아웃에서 빼 영상 위에 띄운다(_float_bar). mpv가 그리는 네이티브 자식 창 위에
        # 보이려면 조작 줄도 네이티브 창이어야 한다.
        self.bottom_bar.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        self.bottom_bar.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors)
        self._bar_floating = False
        bottom = QVBoxLayout(self.bottom_bar)
        bottom.setContentsMargins(8, 0, 8, 4)
        bottom.setSpacing(0)
        self.progress = HighlightProgress()
        self.progress.seek_requested.connect(self.seek)
        self.progress.setFixedHeight(30)
        # 대사 이동·대사 반복은 조작 줄에서 재생 단추 다음 묶음이다. 모아보기에서는 숨기고 같은 자리에 모아보기 단추가 온다
        # (모아보기에는 모아보기 반복이 있다). 대사 줄이 없는 영상에서는 흐리게 둔다. 반복 켜짐은 눌림으로 보인다.
        # 아이콘은 이전·다음 영상(skip)과 헷갈리지 않는 겹화살표(chevrons)와 한 번 반복(repeat-1)을 쓴다.
        self.line_previous_button = self._command_button("", "이전 대사", CommandType.PREVIOUS_LINE, "chevrons-left")
        self.line_repeat_button = self._command_button(
            "대사 반복", "대사 반복", CommandType.TOGGLE_LINE_REPEAT, "repeat-1")
        self.line_repeat_button.setCheckable(True)
        self.line_repeat_button.set_label("대사 반복", "")
        self.line_next_button = self._command_button("", "다음 대사", CommandType.NEXT_LINE, "chevrons-right")
        self.line_buttons = (self.line_previous_button, self.line_repeat_button, self.line_next_button)
        self._has_lines = False
        # 지금 시각은 본문색, 전체 길이는 보조 글자색이다. 초까지만 보여 글자가 1초에 한 번만 바뀐다.
        # 진행 막대 바로 오른쪽에 두어 막대에서 읽은 자리와 시각을 한눈에 맞춰 본다.
        self.position_label = QLabel()
        self.position_label.setTextFormat(Qt.TextFormat.RichText)
        self.position_label.setContentsMargins(CONTROL_SPACING // 2, 0, 0, 0)
        self._show_clock(0, 0)
        # 재생 중 계속 바뀌는 숫자의 폭이 달라지면 진행 막대 길이가 흔들린다.
        set_tabular_numbers(self.position_label)
        progress_row = QHBoxLayout()
        progress_row.setContentsMargins(0, 0, 0, 0)
        progress_row.setSpacing(TIGHT_CONTROL_SPACING)
        progress_row.addWidget(self.progress, 1)
        progress_row.addWidget(self.position_label, 0, Qt.AlignmentFlag.AlignVCenter)
        bottom.addLayout(progress_row)
        # 조작 줄이 창 최소 너비를 넓히지 않게 하고, 좁으면 fit_controls가 단추 글자를 줄인다.
        self.controls = QWidget()
        # 조작 줄 안쪽 묶음은 조작 줄 면(card)을 그대로 보인다. 고스트 단추 뒤로 화면 바탕색 띠가 비치지 않게 한다.
        self.controls.setObjectName('playbackControls')
        self.controls.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row = QHBoxLayout(self.controls)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(CONTROL_SPACING)
        self.list_button = ControlButton("목록으로", "목록으로")
        self.list_button.set_label("목록으로", "목록")
        self.list_button.clicked.connect(window.back_to_list)
        self.list_button.hide()  # 전체 화면에서 머리 줄 대신 쓴다.
        self.previous_button = self._command_button("", "이전 영상", CommandType.PREVIOUS_VIDEO, "skip-back")
        self.pause_button = self._command_button("", "일시정지", CommandType.TOGGLE_PAUSE, "pause")
        self.next_button = self._command_button("", "다음 영상", CommandType.NEXT_VIDEO, "skip-forward")
        # 무작위 이어 재생 켜기/끄기와, 켜져 있을 때 옆에 보이는 범위 이름 단추. 모아보기 중에는 숨긴다.
        self.random_button = self._command_button(
            "", "무작위 이어 재생", CommandType.TOGGLE_RANDOM_CONTINUOUS, "shuffle")
        self.random_button.setCheckable(True)
        self.random_scope_button = ControlButton("", "무작위 이어 재생 범위")
        self.random_scope_button.setToolTip("무작위 이어 재생 범위 바꾸기")
        self.random_scope_button.clicked.connect(self.choose_random_scope)
        self.random_scope_button.hide()
        self._random_scope_shown = None
        # 하이라이트 모아보기 중에만 보인다(show_reel).
        self.reel_previous_button = self._command_button(
            "", REEL_MEANINGS[CommandType.PREVIOUS_HIGHLIGHT], CommandType.PREVIOUS_HIGHLIGHT, "chevron-first")
        self.reel_next_button = self._command_button(
            "", REEL_MEANINGS[CommandType.NEXT_HIGHLIGHT], CommandType.NEXT_HIGHLIGHT, "chevron-last")
        self.reel_repeat_button = self._command_button(
            "반복 꺼짐", "모아보기 반복", CommandType.TOGGLE_REEL_REPEAT, "repeat")
        self.reel_repeat_button.setCheckable(True)
        self.reel_repeat_button.set_label("반복 꺼짐", "")
        self.reel_buttons = (self.reel_previous_button, self.reel_next_button, self.reel_repeat_button)
        for button in self.reel_buttons:
            button.hide()
        self.point_button = self._command_button("지점", "지점 하이라이트 추가", CommandType.POINT_HIGHLIGHT, "diamond")
        self.point_button.set_label("지점", "")
        self.range_button = self._command_button(
            "구간 시작", "구간 하이라이트 시작", CommandType.RANGE_HIGHLIGHT, "brackets")
        self.range_button.setCheckable(True)
        self.range_button.set_label("구간 시작", "")
        # 구간 반복: 지금(없으면 가장 가까운) 구간 하이라이트를 반복한다. 대사 반복처럼 메뉴에만 두고 켜짐은 체크로 보인다.
        self.highlight_repeat_button = self._command_button(
            "구간 반복", "구간 반복", CommandType.TOGGLE_HIGHLIGHT_REPEAT, "repeat")
        self.highlight_repeat_button.setCheckable(True)
        self.highlight_repeat_button.set_label("구간 반복", "")
        self.open_range_label = CompactLabel()
        self.open_range_label.setAccessibleName("열린 구간 시작")
        self.open_range_label.hide()
        # 누르면 목록을 연다. 목록 밖 속도(↑/↓ 키)도 단추에는 그 값 그대로 보인다.
        self.speed_button = ControlButton("속도 1×", "재생 속도 1×")
        self.speed_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.speed_menu = QMenu(self.speed_button)
        for speed in SPEED_CHOICES:
            action = self.speed_menu.addAction(f"{speed:g}×", lambda checked=False, value=speed: self.choose_speed(value))
            action.setCheckable(True)
        self.speed_menu.aboutToShow.connect(self.check_current_speed)
        self.speed_menu.aboutToHide.connect(lambda: QTimer.singleShot(0, self.focus_content))
        self.speed_button.setMenu(self.speed_menu)
        # 지금 음량(음소거면 음소거 모양)을 보이고, 누르면 음량 팝업을 연다. 휠로도 음량 키와 같은 폭으로 바꾼다.
        self.volume_button = VolumeButton("", "음량", self.wheel_volume)
        self.volume_button.set_icon("volume-2")
        self.volume_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        set_tabular_numbers(self.volume_button)  # 음량 숫자가 바뀌어도 단추 폭이 흔들리지 않는다.
        self.audio_panel = AudioPanel()
        self.audio_panel.volume_changed.connect(lambda volume: self.change_audio(self.core.audio.set_volume, volume))
        self.audio_panel.mute_toggled.connect(lambda muted: self.change_audio(self.core.audio.set_muted, muted))
        self.audio_panel.normalization_toggled.connect(self.set_loudness_normalization)
        self.audio_panel.track_chosen.connect(self.choose_audio_track)
        self.volume_menu = audio_menu(self.volume_button, self.audio_panel)
        self.volume_menu.aboutToShow.connect(self.show_audio_panel)
        self.volume_menu.aboutToHide.connect(lambda: QTimer.singleShot(0, self.focus_content))
        self.volume_button.setMenu(self.volume_menu)
        # 자막 메뉴 단추. 자막 표시·원어/번역 전환·화면 번역을 메뉴 하나에 묶어 조작 줄의 자막 단추 셋을 하나로 줄인다.
        # 단추에는 지금 보이는 자막 종류(꺼짐이면 '자막 꺼짐')를 보이고, 자막이 보이는 동안은 켜짐 면이다.
        # 각 항목은 키로도 바로 바꿀 수 있고, 메뉴에는 그 키를 함께 적는다.
        self.subtitles_button = ControlButton("자막 없음", "자막 메뉴", "captions")
        self.subtitles_button.setCheckable(True)
        self.subtitles_button.setChecked(True)
        self.subtitles_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.subtitle_menu = QMenu(self.subtitles_button)
        self.subtitles_action = self._command_action("자막 표시", CommandType.TOGGLE_SUBTITLES)
        self.subtitles_action.setChecked(True)
        self.subtitle_language_action = self._command_action("원어 / 번역 자막 전환", CommandType.TOGGLE_SUBTITLE_LANGUAGE)
        self.subtitle_language_action.setCheckable(False)
        # 화면 번역 자막이 없는 영상에서도 고를 수 있다(꺼짐 모양, 고르면 안내).
        self.onscreen_action = self._command_action("화면 번역 자막", CommandType.TOGGLE_ONSCREEN_TRANSLATION)
        # 자막 시간 맞추기. 지금 보이는 자막을 영상보다 빠르게·늦게 옮기고 영상마다 기억한다. 화면 번역 자막은 영상 장면에서
        # 읽은 시각이라 옮기지 않는다. 원래대로 항목은 지금 값을 이름에 보이고, 맞춘 적 없으면 흐리다.
        self.subtitle_delay_actions = tuple(
            self._command_action(text, CommandType.CHANGE_SUBTITLE_DELAY, amount)
            for text, amount in ((f"자막 {SUBTITLE_DELAY_STEP:g}초 빠르게", -SUBTITLE_DELAY_STEP),
                                 (f"자막 {SUBTITLE_DELAY_STEP:g}초 늦게", SUBTITLE_DELAY_STEP)))
        self.subtitle_delay_reset_action = self._command_action("자막 시간 원래대로", CommandType.RESET_SUBTITLE_DELAY)
        for action in (*self.subtitle_delay_actions, self.subtitle_delay_reset_action):
            action.setCheckable(False)
        self.subtitle_menu.addAction(self.subtitles_action)
        self.subtitle_menu.addAction(self.subtitle_language_action)
        self.subtitle_menu.addSeparator()
        self.subtitle_menu.addAction(self.onscreen_action)
        self.subtitle_menu.addSeparator()
        for action in (*self.subtitle_delay_actions, self.subtitle_delay_reset_action):
            self.subtitle_menu.addAction(action)
        self.subtitle_menu.aboutToShow.connect(self.update_subtitle_delay_actions)
        self.subtitle_menu.aboutToHide.connect(lambda: QTimer.singleShot(0, self.focus_content))
        self.subtitles_button.setMenu(self.subtitle_menu)
        self.subtitle_work_label = QLabel()
        self.subtitle_work_label.setProperty('playbackRole', 'muted')
        set_type_role(self.subtitle_work_label, 'body')
        self.subtitle_work_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.fullscreen_button = self._command_button("", "전체 화면", CommandType.TOGGLE_FULLSCREEN, "maximize")
        self.fullscreen_button.setCheckable(True)
        # 조작 줄에는 영상 플레이어의 기본 조작만 둔다: 재생(모아보기 중에는 모아보기 단추가 이어진다) | 음량·자막.
        # 전체 화면·메뉴는 오른쪽 끝이다. 대사 이동·대사 반복, 하이라이트, 무작위 이어 재생, 재생 속도는
        # 메뉴(⋯) 위쪽 항목으로 옮겼고 키는 그대로다. 옮긴 단추는 상태를 담아 두는 데만 쓰고 늘 숨은 묶음에 둔다.
        # 열린 구간 표시는 끝내야 할 구간이 있다는 상태라 조작 줄에 남긴다. 키 안내는 F1과 메뉴의 첫 항목으로 연다.
        self._menu_only = QWidget(self.controls)
        self._menu_only.hide()
        for widget in (*self.line_buttons, self.random_button, self.random_scope_button, self.point_button,
                       self.range_button, self.highlight_repeat_button, self.speed_button):
            widget.setParent(self._menu_only)
        self.dividers = (GroupDivider(),)
        for widget in (self.list_button, self.previous_button, self.pause_button, self.next_button, *self.reel_buttons,
                       self.dividers[0], self.volume_button, self.subtitles_button, self.open_range_label):
            row.addWidget(widget)
        for divider in self.dividers:
            row.setAlignment(divider, Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self.subtitle_work_label, 1)
        row.addWidget(self.fullscreen_button)
        # 단추·Tab 순서와 같다. 이 단추에 초점이 있어도 재생 키는 그대로 동작한다.
        self.control_buttons = (self.list_button, self.previous_button, self.pause_button, self.next_button,
                                *self.reel_buttons, self.volume_button, self.subtitles_button, self.fullscreen_button)
        # 창이 좁을 때 이 순서대로 짧은 글자로 바꾼다.
        self.menu_button = ControlButton("메뉴", "재생 작업 메뉴", "ellipsis")
        self.menu_button.set_label("메뉴", "")
        self.compact_order = [self.volume_button, self.reel_repeat_button,
                              self.fullscreen_button, self.subtitles_button,
                              self.open_range_label, self.menu_button, self.list_button]
        self.menu_button.setToolTip("재생 작업 메뉴 · 키 안내 F1")
        self.menu_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.menu_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu = QMenu(self.menu_button)
        # 키 안내는 F1로도 열고 닫는다. 열려 있는 동안 체크로 보인다.
        self.key_guide_action = self.menu.addAction("키 안내 · F1", self.toggle_help)
        self.key_guide_action.setCheckable(True)
        self.menu.addSeparator()
        # 조작 줄에서 옮긴 단추. 고르면 숨은 단추를 누른 것과 같고, 메뉴를 열 때 단추의 켜짐·쓸 수 있음·키를 읽어 보인다.
        self.button_actions = {}
        for button, name in ((self.line_previous_button, "이전 대사"), (self.line_repeat_button, "대사 반복"),
                             (self.line_next_button, "다음 대사"), (None, None),
                             (self.point_button, "지점 하이라이트 추가"), (self.range_button, None),
                             (self.highlight_repeat_button, "구간 반복"), (None, None),
                             (self.random_button, "무작위 이어 재생"), (self.random_scope_button, None)):
            if button is None:
                self.menu.addSeparator()
                continue
            action = self.menu.addAction(name or "", lambda checked=False, source=button: self.press_menu_button(source))
            action.setCheckable(button.isCheckable())
            action.name = name
            self.button_actions[button] = action
        # 속도 목록은 메뉴 안의 하위 메뉴다. 제목에 지금 속도를 보인다.
        self.speed_action = self.menu.addMenu(self.speed_menu)
        self.menu.addSeparator()
        for label, callback in (
            ("하이라이트 목록 · 시각·메모 편집", window.show_highlights),
            ("자막 만들기 / 원어 지정", window.subtitles.request),
            ("화면 자막 영역 정하기", self.choose_onscreen_region),
            ("오프닝·엔딩 구간 정하기", self.choose_segments),
            ("번역 CLI / 재시도", window.translations.settings),
            ("자막 검수 / SRT 내보내기", window.show_review),
        ):
            self.menu.addAction(label, lambda checked=False, action=callback: self.run_action(action))
        # Alt+S와 같은 설정 메뉴. 이 메뉴가 닫히고 초점이 영상으로 돌아간 다음에 연다.
        self.menu.addAction("설정 · Alt+S", lambda: QTimer.singleShot(0, window.show_fullscreen_settings_menu))
        self.menu.aboutToShow.connect(self.update_menu_actions)
        self.menu.aboutToHide.connect(lambda: QTimer.singleShot(0, self.focus_content))
        self.menu_button.setMenu(self.menu)
        row.addWidget(self.menu_button)
        bottom.addWidget(self.controls)
        self.message_label = QLabel()
        self.message_label.setWordWrap(True)
        self.message_label.setTextFormat(Qt.TextFormat.PlainText)
        self.message_label.setProperty('playbackRole', 'warning')
        set_type_role(self.message_label, 'body')
        self.message_label.hide()
        self.notice_timer = QTimer(self)
        self.notice_timer.setSingleShot(True)
        self.notice_timer.setInterval(5000)
        self.notice_timer.timeout.connect(lambda: self.show_notice(""))
        bottom.addWidget(self.message_label)
        self._layout.addWidget(self.bottom_bar)
        self.help_panel = PlaybackHelp(window)
        self.help_panel.close_requested.connect(self.close_help)
        self.bar_timer = QTimer(self)
        self.bar_timer.setSingleShot(True)
        self.bar_timer.setInterval(2500)
        self.bar_timer.timeout.connect(self.hide_temporary_bar)
        self.pointer_timer = QTimer(self)
        self.pointer_timer.setInterval(150)
        self.pointer_timer.timeout.connect(self.check_pointer)
        self._pointer_position = QCursor.pos()
        # 조작 줄은 영상 위에 떠서 마우스가 멈추면 숨는다. 보였다 숨어도 영상 크기는 그대로다.
        self._float_bar(True)
        # 한 번 클릭은 재생/일시정지, 두 번 클릭은 전체 화면. 한 번 클릭은 판정 시간이 지나야 실행한다.
        self.click_timer = QTimer(self)
        self.click_timer.setSingleShot(True)
        # 기본 CoarseTimer는 판정 시간보다 몇 ms 일찍 깨울 수 있다. 판정기도 일찍 깨면 다시 기다린다.
        self.click_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.clicks = VideoClickJudge(
            QApplication.styleHints().mouseDoubleClickInterval() / 1000, clock=time.perf_counter,
            timer=SimpleNamespace(start=lambda seconds: self.click_timer.start(math.ceil(seconds * 1000)),
                                  stop=self.click_timer.stop),
            on_click=self.video_clicked)
        self.click_timer.timeout.connect(self.clicks.expire)
        self._surface_button_down = False
        # 메뉴 등 팝업이 마지막으로 받은 누름의 시각. Qt는 팝업 밖 누름으로 팝업을 닫은 뒤
        # 같은 시각을 단 누름을 아래 위젯에 다시 보내므로(replay), 그 누름은 클릭으로 세지 않는다.
        self._popup_press_timestamp = None
        self.details_timer = QTimer(self)
        self.details_timer.setInterval(1000)
        self.details_timer.timeout.connect(self.refresh_details)
        self.details_timer.start()
        window.statusBar().messageChanged.connect(self.show_notice)
        AppEventFilter(self)
        # 조작 줄 → 메뉴 → 머리 줄 순서다.
        order = (self.surface, *self.control_buttons, self.menu_button,
                 self.back_button,
                 self.highlights_button, self.highlights_panel.list, self.surface)
        for first, second in zip(order, order[1:]):
            QWidget.setTabOrder(first, second)
        self.refresh_key_help()

    def _command_action(self, text, kind, amount=0):
        """자막 메뉴 항목. 고르면 같은 이름의 키와 같은 명령을 실행한다. 켬·끔 항목은 체크로 상태를 보인다."""
        action = QAction(text, self)
        action.setCheckable(True)
        action.command = Command(kind, amount)
        action.name = text
        action.triggered.connect(lambda: self.press(action.command))
        return action

    def _command_button(self, text, name, kind, icon_name=None):
        button = ControlButton(text, name, icon_name)
        button.command = Command(kind)
        button.clicked.connect(lambda: self.press(button.command))
        return button

    def press_menu_button(self, button):
        """메뉴로 옮긴 단추의 항목. 숨은 단추가 쓸 수 있을 때만 그 단추의 동작(명령 또는 범위 고르기)을 한다."""
        if button.isEnabled() and not button.isHidden():
            button.click()

    def update_menu_actions(self):
        """메뉴로 옮긴 단추의 상태(보임·쓸 수 있음·켜짐)와 이름·키를 메뉴 항목에 옮긴다."""
        for button, action in self.button_actions.items():
            name = action.name or button.accessibleName()
            command = getattr(button, "command", None)
            keys = self._keys.get(command.kind, '키 미할당') if command else '키 미할당'
            if button is self.random_scope_button:
                # 범위 이름 단추는 툴팁이 곧 할 일과 지금 범위다(예: 무작위 이어 재생 범위 바꾸기 · 지금 현재 결과 2편).
                name = button.toolTip()
            text = name if keys == '키 미할당' else f'{name}\t{keys}'
            if action.text() != text:
                action.setText(text)
            action.setVisible(not button.isHidden())
            action.setEnabled(button.isEnabled())
            action.setChecked(button.isCheckable() and button.isChecked())
            action.setToolTip(button.toolTip())
        self.speed_menu.setTitle(self.speed_button.accessibleName())
        self.speed_action.setToolTip(self.speed_button.toolTip())

    def press(self, command):
        """조작 줄 단추. 키와 같은 명령을 실행하고 바뀐 상태를 바로 보여 준다."""
        self.run_command(command)
        self.update_controls()

    def choose_random_scope(self):
        """범위 이름 단추. 범위 고르기 창(웹 대화상자)을 열고, 고른 범위는 다음 영상부터 쓴다."""
        from .web_dialogs_entries import RandomScopeChooser
        if self.core.random_continuous_enabled:
            self.run_action(lambda: RandomScopeChooser(self.core, self.shell).exec())

    def choose_onscreen_region(self):
        """재생 작업 메뉴의 '화면 자막 영역 정하기'. 지금 장면에서 멈추고 그 위에서 사각형을 끈다."""
        from .onscreen_region_ui import RegionSelector, frame_image
        player, session = self.shell.player, self.core.playback.session
        if player is None or session is None or self.region_selector is not None:
            return
        try:
            player.pause()
            self.shell.sync_position()
        except Exception as error:
            self.show_error(f"일시정지 실패: {error}")
            return
        self.update_controls()
        try:
            image = frame_image(player.video_frame())
        except Exception:
            image = None  # 장면을 못 받아도 영상 화면비 위에서 영역을 정할 수 있다.
        video = self.core.video(session.video_id)
        aspect = (video.width / video.height if video.width and video.height
                  else self.surface.width() / max(1, self.surface.height()))
        video_id = session.video_id
        selector = self.region_selector = RegionSelector(self.surface, image, aspect,
                                                         self.core.onscreen_subtitle_regions(video_id))
        # 대화상자는 끌기·키 입력 처리가 끝난 뒤에 연다.
        selector.selected.connect(lambda rect: QTimer.singleShot(0, lambda: self.confirm_onscreen_region(video_id, rect)))
        selector.changed.connect(lambda region, rect: QTimer.singleShot(
            0, lambda: self.confirm_onscreen_region(video_id, rect, region.id)))
        selector.delete_requested.connect(lambda region: QTimer.singleShot(
            0, lambda: self.confirm_onscreen_region_delete(video_id, region.id)))
        selector.cancelled.connect(self.close_region_selector)
        if self._bar_floating:
            # 전체 화면 조작 줄은 영상 위에 뜬 별도 창이라 영역 덮개보다 위에 그려진다. 정하는 동안 숨긴다.
            self.bar_timer.stop()
            self.bottom_bar.hide()
        selector.show()
        selector.raise_()
        selector.setFocus()

    def choose_segments(self):
        """재생 작업 메뉴의 '오프닝·엔딩 구간 정하기'. 재생은 멈추지 않고, 표시 창의 '지금' 단추가 지금 위치를 찍는다."""
        from .web_dialogs_entries import SegmentsDialog
        session = self.core.playback.session
        if session is None:
            return
        try:
            SegmentsDialog(self.core, session.video_id, self.shell).exec()
        finally:
            self.update_segment_skip()

    def update_segment_skip(self):
        """지금 위치가 구간 안이면 건너뛰기 단추를 보인다. 영역을 정하는 동안에는 숨긴다."""
        skip = self.core.segment_skip() if self.region_selector is None else None
        self.segment_button.show_skip(skip)

    def confirm_onscreen_region(self, video_id, rect, region_id=None):
        """읽을 언어를 웹 업무 대화상자로 확인한다. 확인하면 자막 대기열에 화면 자막 만들기가 들어간다.

        region_id가 있으면 그 영역을 고친다(자리·크기·읽을 언어). 확인하든 취소하든 영역 정하기를 끝낸다.
        자리만 바꾸기면 번역 띠가 새 자리에 바로 보이도록 주기를 기다리지 않고 다시 그린다.
        """
        from .web_dialogs_entries import OnScreenRegionDialog
        if self.region_selector is None:
            return
        try:
            OnScreenRegionDialog(self.core, video_id, rect, self.shell, region_id=region_id).exec()
        finally:
            self.close_region_selector()
            self.refresh_onscreen_translation()

    def confirm_onscreen_region_delete(self, video_id, region_id):
        """고른 영역을 지울지 웹 확인 창으로 묻는다. 확인하든 취소하든 영역 정하기를 끝낸다."""
        from .web_dialogs_entries import OnScreenRegionDeleteDialog
        if self.region_selector is None:
            return
        try:
            OnScreenRegionDeleteDialog(self.core, video_id, region_id, self.shell).exec()
        finally:
            self.close_region_selector()

    def close_region_selector(self):
        selector, self.region_selector = self.region_selector, None
        if selector is not None:
            self.surface.removeEventFilter(selector)
            selector.hide()
            selector.deleteLater()
            self.focus_content()

    def current_speed(self):
        options = getattr(self.shell.player, "playback_options", None)
        return options()[0] if options else 1

    def check_current_speed(self):
        speed = self.current_speed()
        for action, choice in zip(self.speed_menu.actions(), SPEED_CHOICES):
            action.setChecked(choice == speed)

    def choose_speed(self, speed):
        """속도 목록의 값. ↑/↓ 키와 같은 속도 바꾸기 명령으로 지금 속도와의 차이만큼 바꾼다."""
        if self.shell.player:
            self.press(Command(CommandType.CHANGE_SPEED, speed - self.current_speed()))

    def menu_anchor_point(self, menu):
        """조작 줄 단추에 딸린 메뉴를 지금 단추 위치에서 열 전역 좌표. 이 페이지의 메뉴가 아니면 None.

        긴급 탈출 뒤 메뉴를 다시 열 때 쓴다. 숨기기 전과 창 상태(전체 화면)가 달라도 새로 열 때와 같은 자리에 놓인다.
        """
        if menu is self.menu:
            # 키보드로 여는 재생 메뉴(handle_key)와 같은 기준이다.
            return self.menu_button.mapToGlobal(self.menu_button.rect().topRight())
        if menu is self.speed_menu:
            # 속도 목록은 재생 메뉴의 하위 메뉴다. 먼저 다시 연 재생 메뉴의 '재생 속도' 항목 오른쪽에 연다.
            if not self.menu.isVisible():
                return None
            self.update_menu_actions()
            return self.menu.mapToGlobal(self.menu.actionGeometry(self.speed_action).topRight())
        button = {self.volume_menu: self.volume_button, self.subtitle_menu: self.subtitles_button}.get(menu)
        if button is None:
            return None
        # 복귀 직후에는 창 상태가 바뀐 조작 줄(글자 줄이기·여백)이 아직 다시 맞춰지지 않았을 수 있다. 맞춘 뒤의 자리에 연다.
        self.fit_controls()
        for layout in (self.controls.layout(), self.bottom_bar.layout(), self._layout):
            layout.activate()
        return tool_button_menu_point(button, menu)

    def fit_controls(self):
        """조작 줄이 넘치면 compact_order 순서대로 단추 글자를 짧게 바꾸고, 그래도 넘치면 묶음 구분선을 숨기고,
        그래도 넘치면 간격을 좁히고, 그래도 넘치면 단추 안 좌우 여백을 줄인다.

        결과가 같으면 글자·구분선·간격·여백을 건드리지 않으므로, 글자·표시가 바뀔 때마다 불러도 레이아웃 요청이 되풀이되지 않는다.
        """
        row = self.controls.layout()
        widgets = [row.itemAt(index).widget() for index in range(row.count())]
        shown = [widget for widget in widgets if widget and not widget.isHidden()]
        gaps = max(0, len(shown) - 1)
        buttons = [widget for widget in widgets if isinstance(widget, ControlButton)]
        padding_saving = TIGHT_PADDING_SAVING * sum(1 for button in buttons if not button.isHidden())
        tight_now = bool(buttons) and bool(buttons[0].property("tightPadding"))
        # 구분선이 모두 차지하는 폭(구분선마다 선 + 기본 간격 하나).
        divider_space = sum(divider.width() + CONTROL_SPACING for divider in self.dividers)
        dividers_hidden = self.dividers[0].isHidden()
        # 지금 줄인 단추와 숨긴 구분선, 좁힌 간격·여백을 모두 되돌렸을 때 넘치는 폭에서 시작한다.
        excess = (row.minimumSize().width() - self.controls.width()
                  + sum(button.compact_saving() for button in self.compact_order
                        if button.compact and not button.isHidden())
                  + (CONTROL_SPACING - row.spacing()) * gaps
                  + (divider_space if dividers_hidden else 0)
                  + (padding_saving if tight_now else 0))
        if dividers_hidden:
            gaps += len(self.dividers)
        for button in self.compact_order:
            saving = 0 if button.isHidden() else button.compact_saving()
            compact = excess > 0 and saving > 0
            if compact:
                excess -= saving
            button.set_compact(compact)
        hide_dividers = excess > 0
        if hide_dividers:
            excess -= divider_space
            gaps -= len(self.dividers)
        if hide_dividers != dividers_hidden:
            for divider in self.dividers:
                divider.setHidden(hide_dividers)
        spacing = TIGHT_CONTROL_SPACING if excess > 0 else CONTROL_SPACING
        if excess > 0:
            excess -= (CONTROL_SPACING - TIGHT_CONTROL_SPACING) * gaps
        if row.spacing() != spacing:
            row.setSpacing(spacing)
        tight = excess > 0
        if tight != tight_now:
            for button in buttons:
                button.setProperty("tightPadding", tight)
                button.style().unpolish(button)
                button.style().polish(button)

    def focus_content(self):
        if self.isVisible() and QApplication.activeModalWidget() is None:
            (self.region_selector or self.surface).setFocus()

    def seek(self, position=None, *, command=None):
        """마우스와 키보드 탐색은 같은 위치 보고·모아보기 동기화를 거친다."""
        window = self.shell
        if self.region_selector is not None:
            return  # 영역을 정하는 동안 진행 막대로도 장면을 바꾸지 않는다.
        try:
            window.sync_position()
            window.reel.sync()
            if window.player:
                window.user_seeking()
                if command is not None:
                    window.player.execute(command)
                else:
                    window.player.seek_to(position)
        except Exception as error:
            QMessageBox.warning(window, "재생 조작 실패", str(error))

    def run_action(self, action):
        self.close_help()
        try:
            action()
        finally:
            self.refresh_details()
            self.focus_content()

    def refresh_key_help(self):
        self.help_panel.refresh(self.core)
        bindings = {row.command.kind: display_keys(row.keys) for row in self.core.key_bindings()}
        self._keys = bindings
        # 자막 시간처럼 한 종류에 양이 다른 명령이 여럿이면 종류로 묶은 bindings로는 키를 가를 수 없어 명령마다 둔다.
        self._command_keys = {row.command: display_keys(row.keys) for row in self.core.key_bindings()}
        for button, name in ((self.pause_button, '재생/일시정지'), (self.subtitles_action, '자막 켜기/끄기'),
                             (self.fullscreen_button, '전체 화면 켜기/끄기')):
            button.setToolTip(f'{name} · {bindings[button.command.kind]}')
        for action in (self.subtitles_action, self.subtitle_language_action, self.onscreen_action,
                       *self.subtitle_delay_actions):
            self.show_action_keys(action)
        self.update_subtitle_delay_actions()
        self.update_reel_buttons()
        # 기본 키가 없는 명령이라 키가 없으면 툴팁은 기능 이름만 보인다.
        self.segment_button.set_keys(bindings[CommandType.SKIP_SEGMENT])
        random_keys = next(row.keys for row in self.core.key_bindings()
                           if row.command.kind == CommandType.TOGGLE_RANDOM_CONTINUOUS)
        self.random_button.setToolTip('무작위 이어 재생 켜기/끄기'
                                      + (f' · {display_keys(random_keys)}' if random_keys else ''))
        self.point_button.setToolTip(f'지점 하이라이트 추가 · {bindings[CommandType.POINT_HIGHLIGHT]}')
        self.update_range_button()
        self.update_line_buttons()
        self.update_highlight_repeat_button()
        # 속도는 올리기·내리기 두 명령이라 명령 종류 하나로 묶은 bindings 대신 명령마다 읽는다.
        speed_keys = {row.command.amount > 0: display_keys(row.keys) for row in self.core.key_bindings()
                      if row.command.kind == CommandType.CHANGE_SPEED}
        self.speed_button.setToolTip(f'재생 속도 · 올리기 {speed_keys.get(True, "키 미할당")}'
                                     f' / 내리기 {speed_keys.get(False, "키 미할당")}')
        volume_keys = {row.command.amount > 0: display_keys(row.keys) for row in self.core.key_bindings()
                       if row.command.kind == CommandType.CHANGE_VOLUME}
        self._volume_keys = (f'올리기 {volume_keys.get(True, "키 미할당")} / 내리기 {volume_keys.get(False, "키 미할당")}'
                             f' · 음소거 {bindings[CommandType.TOGGLE_MUTE]} · 휠로 조절')
        self.update_volume_button()
        # Esc는 바꿀 수 없는 목록 복귀 키다. 이름은 모아보기 중 표시('모아보기 목록')를 따른다.
        self.list_button.setToolTip(f'{self.list_button.label} · Esc')
        self.update_subtitle_language_tooltip()
        self.update_onscreen_button()
        self.highlights_button.setText('하이라이트 패널 ' + ('접기' if self.highlights_expanded else '펴기'))
        self.highlights_button.setToolTip('하이라이트 패널 접기 / 펴기 · '
                                         + bindings[CommandType.TOGGLE_HIGHLIGHT_LIST])
        point_keys = next(row.keys for row in self.core.key_bindings()
                          if row.command.kind == CommandType.POINT_HIGHLIGHT)
        guidance = (f'지점 하이라이트 키({display_keys(point_keys)})로 지금 순간을 남겨 보세요.'
                    if point_keys else '키 설정에서 지점 하이라이트 키를 정하면 지금 순간을 남길 수 있습니다.')
        self.highlights_panel.empty.setText('아직 하이라이트가 없습니다.\n' + guidance)
        if self._help_requested:
            self.help_panel.place_over(self.surface)

    def toggle_highlights(self):
        # 전체 화면에서는 항상 숨기고, 창 모드의 선택은 보존한다.
        if self.fullscreen:
            return
        self.highlights_expanded = not self.highlights_expanded
        self.highlights_panel.setVisible(self.highlights_expanded)
        self.highlights_button.setChecked(self.highlights_expanded)
        self.refresh_key_help()
        self.focus_content()

    def refresh_highlights(self):
        session = self.core.playback.session
        if session:
            highlights = self.core.highlights(session.video_id)
            self.progress.highlights = highlights
            self.highlights_panel.show_highlights(highlights, self.core.playback.position, video_id=session.video_id)
            self.progress.update()
            self.update_highlight_repeat_button()  # 구간을 지우거나 만들면 구간 반복을 누를 수 있는지가 바뀐다.

    def jump_highlight(self, highlight):
        window = self.shell
        if self.region_selector is not None:
            return  # 영역을 정하는 동안 하이라이트 목록으로도 장면을 바꾸지 않는다.
        try:
            window.sync_position()
            session = self.core.playback.session
            if session is None or session.video_id != highlight.video_id:
                return  # 위치 보고 중 자동 전환된 이전 영상의 클릭은 버린다.
            if not any(h.id == highlight.id for h in self.core.highlights(session.video_id)):
                self.refresh_highlights()
                return
            if self.core.reel_playback is not None:
                # 검수 이동과 같이 기존 복습을 닫고 새 일반 시청으로 전환한다.
                window.end_playback()
                window.set_playback_list(window.library_page.visible_video_ids(), "현재 결과")
                window.play_video(highlight.video_id, start=highlight.start)
            elif window.player:
                window.player.seek_to(highlight.start, resume=True)
            self.focus_content()
        except Exception as error:
            QMessageBox.warning(window, '하이라이트 이동 실패', str(error))

    def toggle_help(self):
        if self._help_requested:
            self.close_help()
        else:
            self._help_requested = True
            self.key_guide_action.setChecked(True)
            self.refresh_key_help()
            self.help_panel.place_over(self.surface)
            self.help_panel.show()
            self.help_panel.raise_()

    def close_help(self):
        self._help_requested = False
        self.key_guide_action.setChecked(False)
        self.help_panel.hide()

    def set_fullscreen(self, enabled):
        self.fullscreen = enabled
        self.header.setVisible(not enabled)
        self.list_button.setVisible(enabled)
        self.fullscreen_button.setChecked(enabled)
        self.fullscreen_button.set_label("전체 화면 끄기" if enabled else "", "")
        self.fullscreen_button.set_icon("minimize" if enabled else "maximize")
        self.highlights_panel.setVisible(not enabled and self.highlights_expanded)
        self.bar_timer.stop()
        self.message_label.setVisible(bool(self._error or (not enabled and self.message_label.text())))
        self._pointer_position = QCursor.pos()
        if enabled:
            # 전체 화면은 영상만 보이게 시작한다. 마우스를 움직이거나 키를 누르면 조작 줄이 보인다.
            self.bottom_bar.hide()
            self.segment_button.reposition()
        else:
            self.reveal_bar()
        if self._help_requested:
            QTimer.singleShot(0, lambda: self.help_panel.place_over(self.surface))

    def _floating_bar_height(self):
        return self.bottom_bar.height() if self._bar_floating and self.bottom_bar.isVisible() else 0

    def _float_bar(self, floating):
        """조작 줄을 레이아웃에서 빼 영상 아래쪽 위에 띄우거나, 레이아웃으로 되돌린다.

        레이아웃 안에서 보였다 숨으면 영상 영역이 그때마다 커졌다 작아져 mpv가 전체 해상도로
        화면을 다시 잡고 Qt도 배치를 다시 한다. 띄우면 영상 크기는 그대로다.
        """
        if floating == self._bar_floating:
            return
        self._bar_floating = floating
        if floating:
            self._layout.removeWidget(self.bottom_bar)
            self._place_bar()
        else:
            self._layout.addWidget(self.bottom_bar)

    def _place_bar(self):
        """띄운 조작 줄을 영상 아래쪽에 맞춘다. 높이는 알림 줄 표시에 따라 바뀐다."""
        if not self._bar_floating:
            return
        surface = self.surface.geometry()
        height = self.bottom_bar.sizeHint().height()
        self.bottom_bar.setGeometry(surface.x(), surface.y() + max(0, surface.height() - height),
                                    surface.width(), min(height, surface.height()))
        # 엔진마다 새로 만드는 mpv 자식 창보다 위에 둔다.
        self.bottom_bar.raise_()
        # 알림 줄로 높이가 바뀌면 건너뛰기 단추도 그 위로 옮긴다.
        self.segment_button.reposition()

    def showEvent(self, event):
        super().showEvent(event)
        self._pointer_position = QCursor.pos()
        self.pointer_timer.start()
        if not self.fullscreen:
            self.reveal_bar()

    def hideEvent(self, event):
        super().hideEvent(event)
        self.pointer_timer.stop()
        self.bar_timer.stop()

    def _pointer_on_bar(self):
        bar = self.bottom_bar
        return bar.isVisible() and bar.rect().contains(bar.mapFromGlobal(QCursor.pos()))

    def reveal_bar(self):
        if self._bar_floating and self.region_selector is None:
            # 영상 위에 띄우므로 보였다 숨어도 영상 크기는 그대로다.
            shown = self.bottom_bar.isVisible()
            self._place_bar()
            self.bottom_bar.show()
            if not shown:
                self.segment_button.reposition()
            self.bar_timer.start()

    def check_pointer(self):
        # mpv의 네이티브 자식 창이 Qt MouseMove를 받지 않는 경우도 감지한다.
        position = QCursor.pos()
        moved = position != self._pointer_position
        self._pointer_position = position
        if (moved and self.isVisible() and self.shell.isActiveWindow()
                and self.rect().contains(self.mapFromGlobal(position))):
            self.reveal_bar()

    def hide_temporary_bar(self):
        if self._bar_floating:
            # 진행 막대를 끌고 있거나 메뉴·알림이 열려 있거나, 초점·마우스가 조작 줄 위에 있으면 숨기지 않고 다시 기다린다.
            if (self.progress.dragging or self.menu.isVisible() or self.speed_menu.isVisible()
                    or self.volume_menu.isVisible() or self.subtitle_menu.isVisible()
                    or self.message_label.isVisible() or self._pointer_on_bar()
                    or self.bottom_bar.isAncestorOf(QApplication.focusWidget())):
                self.bar_timer.start()
            elif not self._error:
                self.bottom_bar.hide()
                self.segment_button.reposition()

    def _accepts_click(self, player):
        return (player is not None and player is self.shell.player and self.isVisible()
                and QApplication.activeModalWidget() is None)

    def press_video(self, timestamp):
        """영상을 누름. 키 안내·메뉴가 열려 있었으면 그것만 닫고, 아니면 클릭 판정에 넘긴다."""
        player = self.shell.player
        if not self._accepts_click(player):
            return
        if (QApplication.activePopupWidget() is not None or timestamp == self._popup_press_timestamp
                or self._help_requested):
            self.clicks.cancel()
            while (popup := QApplication.activePopupWidget()) is not None and popup.close():
                pass
            self.close_help()
            return
        self.focus_content()
        # 클릭은 누름을 받은 엔진에 속한다. 엔진이 바뀌면(다음 영상, 목록 복귀 뒤 재생) 이전 누름과 잇지 않고,
        # 판정 시간 사이에 엔진이 바뀐 클릭은 실행하지 않는다.
        self.clicks.press(time.perf_counter(), player)

    def reset_clicks(self):
        """대기 중인 한 번 클릭과 누름 상태를 버린다. 창을 숨기거나 최소화하거나 목록으로 돌아갈 때 부른다.

        숨긴 사이 남은 클릭이 복원 뒤 실행되면 긴급 탈출로 멈춘 재생을 다시 틀 수 있다.
        """
        self.clicks.cancel()
        self._surface_button_down = False
        self._popup_press_timestamp = None

    def video_clicked(self, click, player):
        if not self._accepts_click(player) or QApplication.activePopupWidget() is not None:
            return  # 판정 시간 사이에 영상이 바뀌었거나 목록·메뉴·창으로 옮겨 갔다.
        self.press(Command(CommandType.TOGGLE_FULLSCREEN if click == VideoClick.DOUBLE
                           else CommandType.TOGGLE_PAUSE))

    def eventFilter(self, watched, event):
        kind = event.type()
        if (kind == QEvent.Type.MouseButtonPress and isinstance(watched, QWidget)
                and watched.windowType() == Qt.WindowType.Popup):
            self._popup_press_timestamp = event.timestamp()
        if watched is self.surface and kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
                                                QEvent.Type.MouseButtonRelease):
            # 비활성(WS_DISABLED) mpv 창의 입력은 엔진별 native QWidget에 도착하고,
            # 기본 QWidget의 ignore 전파로 부모 surface의 이 필터까지 온다.
            # Windows는 두 번째 누름을 DblClick으로만 보내고, 다른 플랫폼은 Press 뒤에 DblClick을 더 보낸다.
            # Press 뒤 떼기 전에 온 DblClick은 같은 누름이라 세지 않고, 한 번/두 번은 판정기가 시각으로 가른다.
            if event.button() == Qt.MouseButton.LeftButton:
                if kind == QEvent.Type.MouseButtonRelease:
                    self._surface_button_down = False
                elif kind == QEvent.Type.MouseButtonPress or not self._surface_button_down:
                    self._surface_button_down = True
                    self.press_video(event.timestamp())
        if watched is self.controls and kind in (QEvent.Type.Resize, QEvent.Type.LayoutRequest):
            # 창 크기뿐 아니라 단추 글자·표시가 바뀌어도 다시 맞춘다.
            self.fit_controls()
        if watched is self.surface and kind == QEvent.Type.Resize and self._help_requested:
            QTimer.singleShot(0, lambda: self.help_panel.place_over(self.surface))
        if self._bar_floating and (watched is self.surface and kind in (QEvent.Type.Resize, QEvent.Type.Move)
                                   or watched is self.bottom_bar and kind == QEvent.Type.LayoutRequest):
            # 창 크기가 바뀌거나 알림 줄이 보였다 숨어 조작 줄 높이가 바뀌면 영상 아래쪽에 다시 맞춘다.
            self._place_bar()
        if ((watched is self or watched is self.shell) and kind == QEvent.Type.Hide
                or watched is self.shell and kind == QEvent.Type.WindowStateChange and self.shell.isMinimized()):
            self.reset_clicks()
        if watched is self.shell:
            if kind in (QEvent.Type.Move, QEvent.Type.Resize) and self._help_requested:
                QTimer.singleShot(0, lambda: self.help_panel.place_over(self.surface))
            elif kind in (QEvent.Type.Hide, QEvent.Type.WindowDeactivate):
                self.help_panel.hide()
            elif kind == QEvent.Type.WindowActivate and self._help_requested and self.isVisible():
                self.help_panel.place_over(self.surface)
                self.help_panel.show()
        if kind == QEvent.Type.MouseMove and self.isVisible() and self.shell.isActiveWindow():
            if isinstance(watched, QWidget) and (watched is self or self.isAncestorOf(watched)):
                self.reveal_bar()
        return super().eventFilter(watched, event)

    def show_notice(self, text, *, reveal=False):
        self.notice_timer.stop()
        self.message_label.setText(self._error or text)
        self.message_label.setVisible(bool(self._error or (text and (reveal or not self.fullscreen))))
        if text and (reveal or not self.fullscreen):
            # 알림은 조작 줄 안에 있으므로 숨어 있던 조작 줄도 함께 보인다.
            self.reveal_bar()
        if text and not self._error:
            self.notice_timer.start()

    def refresh_details(self):
        if not self.isVisible() or self.core.playback.session is None:
            return
        video_id = self.core.playback.session.video_id
        self._details = self.core.library_details(video_id)
        # 검수·받아쓰기·화면 자막 읽기가 끝나 대사 줄이 생기거나 사라진 것도 이 주기로 읽는다.
        self._has_lines = self.core.playback_has_lines()
        self._random_scope_shown = None  # 태그 이름이 바뀌었을 수 있어 범위 이름을 다시 읽는다.
        # 영역을 고치거나 지워 화면 번역 자막이 사라진 것도 이 주기로 읽는다.
        self.refresh_onscreen_translation()
        self.refresh_highlights()
        self.update_controls()

    def show_action_keys(self, action):
        """메뉴 항목 오른쪽에 그 명령의 키를 적는다(탭 뒤 글자는 메뉴가 오른쪽 끝에 맞춘다). 키가 없으면 이름만 둔다."""
        keys = self._command_keys.get(action.command, self._keys[action.command.kind])
        text = action.name if keys == '키 미할당' else f'{action.name}\t{keys}'
        if action.text() != text:
            action.setText(text)

    def subtitle_delay(self):
        """지금 재생 중인 영상에서 맞춘 자막 시간(초). 재생 중이 아니면 0이다."""
        session = self.core.playback.session
        return self.core.subtitle_delay(session.video_id) if session is not None else 0.0

    def update_subtitle_delay_actions(self):
        """원래대로 항목은 지금 자막 시간을 이름에 보이고, 맞춘 적 없으면 흐리다."""
        delay = self.subtitle_delay()
        action = self.subtitle_delay_reset_action
        action.name = "자막 시간 원래대로" + (f" · 지금 {delay_amount(delay)}" if delay else "")
        action.setEnabled(bool(delay))
        self.show_action_keys(action)

    def change_subtitle_delay(self, command) -> bool:
        """자막 시간 맞추기 명령을 지금 영상에 저장하고 엔진에 넣는다. 재생 중이 아니면 하지 않는다."""
        session = self.core.playback.session
        if session is None:
            return False
        delay = self.core.execute_subtitle_delay_command(session.video_id, command)
        if set_delay := getattr(self.shell.player, "set_subtitle_delay", None):
            set_delay(delay)
        self.update_subtitle_delay_actions()
        return True

    def update_subtitle_language_tooltip(self):
        task = translation_task(self._details.spoken_language if self._details else None)
        self.subtitle_language_action.name = f'원어 / {task.subtitle_label} 전환'
        self.subtitle_language_action.setToolTip(
            f'{self.subtitle_language_action.name} · {self._keys[CommandType.TOGGLE_SUBTITLE_LANGUAGE]}')
        self.show_action_keys(self.subtitle_language_action)

    def update_onscreen_button(self):
        """화면 번역 항목은 체크로 켬을 보인다. 화면 번역 자막이 없는 영상은 꺼짐 모양이다."""
        display = self._onscreen
        self.onscreen_action.setChecked(display.shown)
        keys = self._keys[CommandType.TOGGLE_ONSCREEN_TRANSLATION]
        self.onscreen_action.setToolTip(f"화면 번역 자막 켜기/끄기 · {keys}" if display.available
                                        else f"{NO_ONSCREEN_TRANSLATION} · {keys}")
        self.update_subtitles_button()

    def update_subtitles_button(self):
        """자막 메뉴 단추의 글자·켜짐 면·툴팁. 자막을 끄면 '자막 꺼짐', 켜져 있으면 지금 자막 종류를 보인다."""
        visible = self.subtitles_action.isChecked()
        label = self._subtitle_language[0] if visible else "자막 꺼짐"
        self.subtitles_button.set_label(label, "")
        self.subtitles_button.set_icon("captions" if visible else "captions-off")
        self.subtitles_button.setChecked(visible)
        onscreen = "켜짐" if self.onscreen_action.isChecked() else "꺼짐"
        self.subtitles_button.setAccessibleName(f"자막 메뉴 · {label} · 화면 번역 {onscreen}")
        self.subtitles_button.setToolTip(f"자막 · {label} · 화면 번역 {onscreen}")

    def refresh_onscreen_translation(self):
        """지금 영상의 화면 번역 자막을 다시 읽어 그린다(새 영상, 보는 중 완성·검수·영역 변경).

        보는 중에 없음에서 있음으로 바뀌면 켬 상태일 때 바로 그리고 재생 상태 표시로 알린다.
        """
        session = self.core.playback.session
        video_id = session.video_id if session else None
        regions = self.core.onscreen_translation_regions(video_id) if video_id is not None else None
        previous = self._onscreen
        self._onscreen = replace(previous, video_id=video_id, regions=regions)
        self.draw_onscreen_translation()
        self.update_onscreen_button()
        completed = video_id is not None and previous.video_id == video_id and not previous.available
        if completed and self._onscreen.shown and self.shell.player is not None:
            show_status = getattr(self.shell.player, "show_status", None)
            if show_status:
                show_status("화면 번역 자막을 켰습니다", STATUS_SECONDS)

    def onscreen_translation_changed(self, video_id):
        """화면 번역 완성·검수 수정 신호. 지금 보는 영상이면 1초 주기를 기다리지 않고 다시 읽는다."""
        session = self.core.playback.session
        if session is not None and session.video_id == video_id:
            self.refresh_onscreen_translation()

    def draw_onscreen_translation(self):
        """지금 위치에 맞는 띠 묶음과 받아쓰기 자막 자리를 엔진에 맞춘다. 바뀐 것만 보낸다.

        엔진이 바뀌었으면 새 엔진에는 아무것도 없는 것으로 보고 처음부터 그린다.
        닫는 중인 엔진(위치 타이머가 멈춤)에는 보내지 않는다.
        """
        player = self.shell.player
        if player is None or not self.shell.position_timer.isActive():
            return
        display = self._onscreen.on_player(player)
        bands, raised = display.target(self.core.playback.position)
        if raised != display.subtitles_raised:
            if setter := getattr(player, "set_subtitles_raised", None):
                setter(raised)
        if bands != display.bands:
            if bands:
                if show := getattr(player, "show_onscreen_translation", None):
                    show(bands)
            elif clear := getattr(player, "clear_onscreen_translation", None):
                clear()
        self._onscreen = replace(display, bands=bands, subtitles_raised=raised)

    def toggle_onscreen_translation(self) -> bool:
        """화면 번역 자막 켜기/끄기. 없는 영상이면 상태를 바꾸지 않고 안내하며 False를 돌려준다."""
        if not self._onscreen.available:
            self.shell.statusBar().showMessage(NO_ONSCREEN_TRANSLATION, 4000)
            return False
        self._onscreen = replace(self._onscreen, enabled=not self._onscreen.enabled)
        self.draw_onscreen_translation()
        self.update_onscreen_button()
        return True

    def retire_onscreen_translation(self, player):
        """엔진을 내리기 전에 그 엔진의 띠를 지운다. 닫히는 마지막 장면에 띠가 남지 않는다."""
        display = self._onscreen
        if display.player is not player:
            return
        if display.bands and (clear := getattr(player, "clear_onscreen_translation", None)):
            clear()
        self._onscreen = replace(display, player=None, bands=(), subtitles_raised=False)

    def reset_onscreen_translation(self):
        """재생 화면을 떠났다(목록·모아보기 목록 복귀). 다음 재생은 켬으로 시작한다."""
        self._onscreen = OnScreenTranslationDisplay()
        self.update_onscreen_button()

    def update_range_button(self):
        """열린 구간이 있으면 구간 단추가 '구간 끝내기'로 바뀌고 눌린 상태가 된다."""
        opened = self.core.open_highlight_start is not None
        self.range_button.set_label("구간 끝내기" if opened else "구간 시작", "")
        self.range_button.setChecked(opened)
        name = "구간 하이라이트 끝내기" if opened else "구간 하이라이트 시작"
        self.range_button.setAccessibleName(name)
        self.range_button.setToolTip(f"{name} · {self._keys[CommandType.RANGE_HIGHLIGHT]}")

    def update_reel_buttons(self):
        """모아보기 중에만 모아보기 단추를 보인다. 이때 ⏮ ⏭는 PgUp/PgDn의 모아보기 뜻(키 안내와 같은 이름)이다."""
        for button in self.reel_buttons:
            button.setVisible(self._reel)
        for button, name in ((self.previous_button, '이전 영상'), (self.next_button, '다음 영상')):
            button.setAccessibleName(REEL_MEANINGS[button.command.kind] if self._reel else name)
        for button in (self.previous_button, self.next_button, self.reel_previous_button, self.reel_next_button):
            button.setToolTip(f'{button.accessibleName()} · {self._keys[button.command.kind]}')
        self.reel_repeat_button.setToolTip(f'모아보기 반복 켜기/끄기 · {self._keys[CommandType.TOGGLE_REEL_REPEAT]}')

    def update_random_buttons(self):
        """모아보기가 아니면 🔀를 보이고 켜짐을 눌림 상태로 표시한다. 켜져 있으면 옆에 범위 이름 단추를 보인다."""
        enabled = self.core.random_continuous_enabled and not self._reel
        self.random_button.setVisible(not self._reel)
        self.random_button.setChecked(enabled)
        self.random_scope_button.setVisible(enabled)
        shown = (self.core.random_continuous_scope, self.core.playback_source_name) if enabled else None
        if shown is None or shown == self._random_scope_shown:
            return
        self._random_scope_shown = shown
        label = self.core.random_continuous_scope_label()
        self.random_scope_button.set_label(label.text, label.compact)
        self.random_scope_button.setAccessibleName(f"무작위 이어 재생 범위 {label.description}")
        self.random_scope_button.setToolTip(f"무작위 이어 재생 범위 바꾸기 · 지금 {label.description}")

    def update_line_buttons(self):
        """대사 단추는 대사 줄이 있는 일반 재생에서만 누를 수 있고, 대사 반복 켜짐을 눌림 상태로 보인다."""
        usable = self._has_lines and not self._reel
        reason = "" if usable else " · 대사가 없습니다"
        repeat = self.core.line_repeat
        self.line_repeat_button.setChecked(repeat is not None)
        self.line_repeat_button.setAccessibleName("대사 반복 " + ("켜짐" if repeat is not None else "꺼짐"))
        for button, name in ((self.line_previous_button, "이전 대사"), (self.line_repeat_button, "대사 반복 켜기/끄기"),
                             (self.line_next_button, "다음 대사")):
            button.setVisible(not self._reel)
            button.setEnabled(usable)
            button.setToolTip(f"{name} · {self._keys[button.command.kind]}{reason}")

    def update_highlight_repeat_button(self):
        """구간 반복은 구간 하이라이트가 있는 일반 재생에서만 누를 수 있고, 켜짐을 눌림 상태로 보인다. 모아보기에서는 숨긴다."""
        button = self.highlight_repeat_button
        repeat = self.core.highlight_repeat
        usable = not self._reel and any(h.end is not None for h in self.progress.highlights)
        button.setChecked(repeat is not None)
        button.setAccessibleName("구간 반복 " + ("켜짐" if repeat is not None else "꺼짐"))
        button.setVisible(not self._reel)
        button.setEnabled(usable or repeat is not None)
        reason = "" if usable else " · 구간 하이라이트가 없습니다"
        button.setToolTip(f"구간 반복 켜기/끄기 · {self._keys[button.command.kind]}{reason}")

    def show_reel_repeat(self, repeat):
        self.reel_repeat_button.setChecked(repeat)
        self.reel_repeat_button.set_label(f"반복 {'켜짐' if repeat else '꺼짐'}", "")

    def update_controls(self):
        """조작 줄의 재생·자막 상태를 플레이어와 코어에서 읽어 보여 준다."""
        self.update_range_button()
        self.update_onscreen_button()
        self.update_random_buttons()
        # 명령이 실행되지 않은 단추 누름이 눌림 상태만 바꿔 두지 않게 코어 상태로 되돌린다.
        self.show_reel_repeat(self._reel and self.core.reel_repeat)
        self.update_line_buttons()
        self.update_highlight_repeat_button()
        self.update_volume_button()
        player = self.shell.player
        # stop_player는 엔진을 닫은 뒤 마지막 위치 보고를 저장한다.
        # 그 보고로 화면을 갱신할 때는 종료된 mpv 속성을 다시 읽지 않는다.
        if not player or not self.shell.position_timer.isActive():
            return
        options = getattr(player, "playback_options", None)
        speed, visible = options() if options else (1, True)
        paused = getattr(player, "paused", False)
        self.speed_button.set_label(f"속도 {speed:g}×", f"{speed:g}×")
        self.speed_button.setAccessibleName(f"재생 속도 {speed:g}×")
        self.pause_button.set_icon("play" if paused else "pause")
        self.pause_button.setAccessibleName("재생" if paused else "일시정지")
        self.subtitles_action.setChecked(visible)
        details = self._details
        if details is None:
            return
        task = translation_task(details.spoken_language)
        if not details.original_lines:
            language = ("자막 없음", "없음")
        elif self.core.playback_subtitle_language == "translated":
            language = (task.subtitle_label, task.short_label)
        else:
            language = ("원어 자막", "원어")
        self._subtitle_language = language
        # 원어/번역을 바꿀 자막이 없으면 메뉴 항목을 흐리게 하지 않는다. 고르면 왜 안 되는지 안내가 뜬다.
        self.update_subtitle_language_tooltip()
        self.update_subtitles_button()
        work = {"queued": "대기", "transcribing": "만드는 중", "translating": "진행 중",
                "held": "보류", "failed": "실패"}
        labels = []
        if details.subtitle_state in work:
            labels.append(f"원어 {work[details.subtitle_state]}")
        if details.translation_state in work:
            labels.append(f"{task.label} {work[details.translation_state]}")
        self.subtitle_work_label.setText(" · ".join(labels))
        self.subtitle_work_label.setToolTip(self.subtitle_work_label.text())

    def update_volume_button(self):
        audio = self.core.audio
        wide, compact, name = volume_labels(audio.volume, audio.muted)
        self.volume_button.set_label(wide, compact)
        self.volume_button.set_icon(volume_icon(audio.volume, audio.muted))
        self.volume_button.setAccessibleName(name)
        # 좁은 창에서는 단추에 아이콘만 남으므로 지금 음량은 툴팁 앞에 둔다.
        self.volume_button.setToolTip(f'{name} · {self._volume_keys}')

    def audio_tracks(self):
        tracks = getattr(self.shell.player, "audio_tracks", None)
        return tracks() if tracks and self.shell.position_timer.isActive() else ()

    def show_audio_panel(self):
        """팝업을 열 때 지금 음량·음소거·평준화와 지금 영상의 음성 트랙을 그린다."""
        audio = self.core.audio
        self._audio_panel_source = (self.shell.player, self.core.playback.session)
        self.audio_panel.show_state(audio.volume, audio.muted, audio.loudness_normalization, self.audio_tracks())

    def flash(self, status):
        show_status = getattr(self.shell.player, "show_status", None)
        if status and show_status:
            show_status(status, STATUS_SECONDS)

    def change_audio(self, change, value):
        """팝업의 음량 막대·음소거 체크. 키 명령과 같은 규칙과 재생 상태 표시를 따른다."""
        if change(value):
            self.shell.apply_audio()
            self.flash(self.core.audio.status())
            self.audio_panel.show_muted(self.core.audio.muted)  # 음량을 바꿔 풀린 음소거를 체크에 보인다.
        self.update_controls()

    def set_loudness_normalization(self, enabled):
        if self.core.audio.set_loudness_normalization(enabled):
            self.shell.apply_audio()
            self.flash(self.loudness_status())

    def loudness_status(self):
        return f"음량 평준화 {'켜짐' if self.core.audio.loudness_normalization else '꺼짐'}"

    def wheel_volume(self, steps):
        """음량 단추 위 휠. 음량 올리기 키와 같은 폭으로 바꾼다."""
        step = next((abs(row.command.amount) for row in self.core.key_bindings()
                     if row.command.kind == CommandType.CHANGE_VOLUME and row.command.amount), DEFAULT_VOLUME_STEP)
        self.press(Command(CommandType.CHANGE_VOLUME, step * steps))

    def choose_audio_track(self, track):
        """음량 팝업의 트랙 목록. 재생 위치는 그대로 두고 바꾸며, 고른 트랙을 영상에 기억한다.

        팝업이 열린 사이 자동 전환(무작위 이어 재생·모아보기)으로 영상이 바뀌었으면 이전 영상의 트랙이므로 버린다.
        """
        if self._audio_panel_source != (self.shell.player, self.core.playback.session):
            self.volume_menu.close()
            return
        if self.select_audio_track(track):
            self.flash(self.audio_track_status(track, len(self.audio_tracks())))

    def select_audio_track(self, track) -> bool:
        player, session = self.shell.player, self.core.playback.session
        select = getattr(player, "select_audio_track", None)
        if select is None or session is None:
            return False
        select(track.id)
        self.core.remember_audio_track(session.video_id, track)
        return True

    @staticmethod
    def audio_track_status(track, count):
        return f"음성 트랙 {track.order}/{max(count, track.order)} · {track.name}"

    def cycle_audio_track(self) -> bool:
        """음성 트랙 바꾸기 명령. 다음 트랙으로, 끝이면 처음으로 넘긴다. 바꿀 트랙이 없으면 안내만 한다."""
        tracks = self.audio_tracks()
        track = next_audio_track(tracks)
        if track is None:
            self.flash(ONE_AUDIO_TRACK if tracks else NO_AUDIO_TRACK)
            return False
        if not self.select_audio_track(track):
            return False
        self._track_status = self.audio_track_status(track, len(tracks))
        return True

    def show_position(self, position, duration, open_start, range_keys):
        session = self.core.playback.session
        if session and self._shown_session is not session:
            self.progress.cancel_drag()
            self._shown_session = session
            self._error = ""
            self.show_notice("")
            video = self.core.video(session.video_id)
            series = self.core.series_for_video(session.video_id)
            episode = f" · {series.video_ids.index(video.id) + 1}/{len(series.video_ids)}" if series else ""
            self.title_label.setText(video.title + episode)
            self.title_label.setToolTip(video.title + episode)
            # 보이는 화면이면 refresh_details가 화면 번역 자막도 읽는다. 숨은 창이면 그것만 읽어 옛 영상의 줄을 그리지 않는다.
            self.refresh_details()
            if not self.isVisible():
                self.refresh_onscreen_translation()
        self.progress.duration = duration
        self.progress.position = position
        self.progress.open_start = open_start
        self.progress.update()
        if session:
            self.highlights_panel.show_highlights(self.progress.highlights, position, video_id=session.video_id)
        self._show_clock(position, duration)
        start = clock(open_start) if open_start is not None else ""
        self.open_range_label.set_label(f"구간 시작 {start}" if start else "", f"【 {start}" if start else "")
        self.open_range_label.setVisible(open_start is not None)
        self.position_label.setToolTip(f"구간 시작 {timestamp(open_start)} · {range_keys}: 끝내기"
                                      if open_start is not None else "")
        self.open_range_label.setToolTip(self.position_label.toolTip())
        self.draw_onscreen_translation()
        self.update_segment_skip()
        self.update_controls()

    def _show_clock(self, position, duration):
        muted = PLAYBACK_COLORS['muted-foreground']
        self.position_label.setText(f"{clock(position)}<span style=\"color: {muted}\"> / {clock(duration)}</span>")

    def show_reel(self, current, repeat, keys):
        self._reel = current is not None
        self.reel_label.setVisible(current is not None)
        self.back_button.setText("모아보기 목록 · Esc" if current else "목록으로 · Esc")
        self.list_button.set_label("모아보기 목록" if current else "목록으로", "목록")
        self.list_button.setAccessibleName(self.list_button.label)
        self.list_button.setToolTip(f"{self.list_button.label} · Esc")
        if current:
            self.reel_label.setText(f"하이라이트 {current.index}/{current.total} · 반복 {'켜짐' if repeat else '꺼짐'}")
        self.show_reel_repeat(bool(current and repeat))
        self.update_reel_buttons()
        self.update_line_buttons()
        self.update_highlight_repeat_button()
        self.update_random_buttons()
        if self._help_requested:
            self.refresh_key_help()

    def show_error(self, text):
        self._error = text
        self.show_notice(text)
        self.reveal_bar()

    def handle_key(self, event) -> bool:
        window = self.shell
        self.reveal_bar()
        if self.region_selector is not None:
            return self.region_selector.handle_key(event)
        if event.key() == Qt.Key.Key_F1 and event.modifiers() == Qt.KeyboardModifier.NoModifier:
            if not event.isAutoRepeat():
                self.toggle_help()
            return True
        if event.key() == Qt.Key.Key_Escape:
            if not event.isAutoRepeat():
                if self._help_requested:
                    self.close_help()
                elif window.isFullScreen():
                    window.set_playback_fullscreen(False)
                else:
                    window.back_to_list()
            return True
        command = window.core.command_for_key(key_name(event) or "")
        focus = QApplication.focusWidget()
        # 목록 탐색과 항목 열기는 그대로 두되, 수정키를 조합해 등록한 재생 명령이 우선한다.
        plain_key = event.modifiers() in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.KeypadModifier)
        if focus is self.highlights_panel.list and (plain_key or command is None):
            if event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab, Qt.Key.Key_Up, Qt.Key.Key_Down,
                               Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
                return False
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
                if not event.isAutoRepeat():
                    self.highlights_panel.activate(self.highlights_panel.list.currentItem())
                return True
        if (focus in (self.menu_button, self.back_button, self.highlights_button, *self.control_buttons)
                and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab)):
            return False
        # 초점 단추는 Space로만 누른다. Enter를 비롯한 다른 키는 아래에서 지금 키 배치의 재생 명령이 된다.
        if (focus in (self.back_button, self.highlights_button, *self.control_buttons)
                and event.key() == Qt.Key.Key_Space and event.modifiers() == Qt.KeyboardModifier.NoModifier):
            return False
        if (focus is self.menu_button
                and event.modifiers() == Qt.KeyboardModifier.NoModifier
                and event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Down)):
            if not event.isAutoRepeat():
                self.menu.popup(self.menu_button.mapToGlobal(self.menu_button.rect().topRight()))
            return True
        return command is not None and self.run_command(command, repeated=event.isAutoRepeat())

    def run_command(self, command, *, repeated=False) -> bool:
        """재생 명령 하나를 실행한다. 키·단추가 모두 이 경로를 써서 동작이 갈라지지 않는다.

        repeated는 키를 누르고 있어 반복된 입력이다. 처리하지 않은 명령이면 False다.
        """
        window = self.shell
        if command.kind == CommandType.TOGGLE_HIGHLIGHT_LIST:
            if not repeated:
                self.toggle_highlights()
            return True
        if command.kind == CommandType.TOGGLE_FULLSCREEN:
            if not repeated:
                window.set_playback_fullscreen(not window.isFullScreen())
            return True
        if not window.player:
            return False
        if self.region_selector is not None:
            # 화면 자막 영역을 정하는 동안은 멈춘 장면을 바꾸지 않는다. 덮개 밖 단추로 눌러도 같다.
            return True
        changed = False
        status = None
        try:
            if command.kind in (CommandType.PREVIOUS_VIDEO, CommandType.NEXT_VIDEO):
                if not repeated:
                    window.sync_position()
                    target = window.core.execute_video_command(command, window.playback_list)
                    if target is not None:
                        window.play_video(target)
                    else:
                        window.reel.sync()
            elif window.core.is_highlight_command(command):
                if repeated or window.sync_position() is None:
                    return True
                window.reel.sync()
                if window.core.playback.session is None:
                    return True
                target = window.core.execute_highlight_command(command)
                if target is not None:
                    window.player.seek_to(target)
                window.reel.sync()
                window.refresh_highlights()
                window.sync_position()
                changed = True
            elif window.core.is_line_command(command):
                # 이전·다음 대사는 누르고 있으면 연달아 넘기고, 대사 반복 켜기/끄기는 되풀이 입력을 무시한다.
                if command.kind == CommandType.TOGGLE_LINE_REPEAT and repeated:
                    return True
                if window.sync_position() is None or window.core.playback.session is None:
                    return True
                move = window.core.execute_line_command(command)
                if move.target is not None:
                    self.seek(move.target)
                status = move.status
                self.update_line_buttons()
                self.update_highlight_repeat_button()
            elif command.kind == CommandType.TOGGLE_HIGHLIGHT_REPEAT:
                # 켜기/끄기라 되풀이 입력을 무시한다. 지금 위치가 대상 구간 밖이면 구간 시작으로 간다.
                if repeated or window.sync_position() is None or window.core.playback.session is None:
                    return True
                move = window.core.toggle_highlight_repeat()
                if move.target is not None:
                    # 다시 동기화하면 직전 탐색의 늦은 위치 보고가 방금 켠 반복을 해제할 수 있다.
                    window.user_seeking()
                    window.player.seek_to(move.target)
                status = move.status
                self.update_line_buttons()
                self.update_highlight_repeat_button()
            elif command.kind == CommandType.TOGGLE_SUBTITLE_LANGUAGE:
                if not repeated:
                    changed = window.translations.toggle()
            elif command.kind == CommandType.TOGGLE_ONSCREEN_TRANSLATION:
                if not repeated:
                    changed = self.toggle_onscreen_translation()
            elif command.kind == CommandType.TOGGLE_RANDOM_CONTINUOUS:
                # 켜면 범위는 재생을 시작한 목록이고, 끄면 영상 끝에서 멈춘다. 모아보기 중에는 🔀가 숨어 키도 동작하지 않는다.
                if not repeated and window.core.reel_playback is None:
                    window.core.set_random_continuous_enabled(not window.core.random_continuous_enabled)
                    changed = True
            elif command.kind == CommandType.CHANGE_VOLUME:
                # 누르고 있으면 계속 바뀐다. 0·100%에서 더 바뀌지 않으면 표시하지 않는다.
                changed = window.core.audio.change_volume(command.amount)
            elif command.kind == CommandType.TOGGLE_MUTE:
                changed = not repeated and window.core.audio.toggle_mute()
            elif command.kind == CommandType.TOGGLE_LOUDNESS_NORMALIZATION:
                changed = not repeated and window.core.audio.set_loudness_normalization(
                    not window.core.audio.loudness_normalization)
            elif command.kind == CommandType.CYCLE_AUDIO_TRACK:
                changed = not repeated and self.cycle_audio_track()
            elif command.kind == CommandType.SEEK:
                self.seek(command=command)
            elif command.kind in (CommandType.CHANGE_SUBTITLE_DELAY, CommandType.RESET_SUBTITLE_DELAY):
                # 누르고 있으면 계속 옮긴다. 원래대로는 이미 0초여도 지금 값을 재생 상태 표시로 보인다.
                changed = self.change_subtitle_delay(command)
            elif command.kind == CommandType.SKIP_SEGMENT:
                # 구간 밖에서는 아무것도 하지 않는다. 모아보기·기록하지 않는 재생에서는 코어가 구간을 주지 않는다.
                if not repeated and window.sync_position() is not None:
                    skip = window.core.skip_segment()
                    if skip is not None:
                        window.skip_segment(skip)
                        status = skip.status
                        self.segment_button.show_skip(None)
            else:
                window.player.execute(command)
                changed = True
            if changed and command.kind in (CommandType.CHANGE_VOLUME, CommandType.TOGGLE_MUTE,
                                            CommandType.TOGGLE_LOUDNESS_NORMALIZATION):
                window.apply_audio()
                self.update_volume_button()
            # 바꾸지 못했거나 실패한 조작은 재생 상태 표시 없이 지금처럼 안내·경고로만 알린다.
            if changed:
                status = self.playback_status(command)
            show_status = getattr(window.player, "show_status", None)
            if status and show_status:
                show_status(status, STATUS_SECONDS)
        except Exception as error:
            QMessageBox.warning(window, "재생 조작 실패", str(error))
        return True

    def playback_status(self, command):
        """명령으로 바뀐 지금 상태를 재생 상태 표시 문구로 읽는다. 표시하지 않는 명령이면 None."""
        player, core = self.shell.player, self.core
        if command.kind == CommandType.TOGGLE_PAUSE:
            return "▶ 재생" if not getattr(player, "paused", False) else "⏸ 일시정지"
        options = getattr(player, "playback_options", None)
        speed, visible = options() if options else (1, True)
        if command.kind == CommandType.CHANGE_SPEED:
            return f"{speed:g}×"
        if command.kind == CommandType.TOGGLE_SUBTITLES:
            return "자막 켜짐" if visible else "자막 꺼짐"
        if command.kind == CommandType.TOGGLE_SUBTITLE_LANGUAGE:
            if core.playback_subtitle_language == "translated":
                return core.subtitle_task(core.playback.session.video_id).subtitle_label
            return "원어 자막"
        if command.kind == CommandType.POINT_HIGHLIGHT:
            return "◆ 지점 하이라이트 추가"
        if command.kind == CommandType.RANGE_HIGHLIGHT:
            return "【 구간 시작" if core.open_highlight_start is not None else "】 구간 끝"
        if command.kind == CommandType.TOGGLE_REEL_REPEAT and core.reel_playback is not None:
            return f"모아보기 반복 {'켜짐' if core.reel_repeat else '꺼짐'}"
        if command.kind == CommandType.TOGGLE_ONSCREEN_TRANSLATION:
            return "화면 번역 자막 " + ("켜짐" if self._onscreen.enabled else "꺼짐")
        if command.kind == CommandType.TOGGLE_RANDOM_CONTINUOUS:
            return f"🔀 무작위 이어 재생 {'켜짐' if core.random_continuous_enabled else '꺼짐'}"
        if command.kind in (CommandType.CHANGE_VOLUME, CommandType.TOGGLE_MUTE):
            return core.audio.status()
        if command.kind == CommandType.TOGGLE_LOUDNESS_NORMALIZATION:
            return self.loudness_status()
        if command.kind == CommandType.CYCLE_AUDIO_TRACK:
            return self._track_status
        if command.kind in (CommandType.CHANGE_SUBTITLE_DELAY, CommandType.RESET_SUBTITLE_DELAY):
            return delay_label(self.subtitle_delay())
        return None
