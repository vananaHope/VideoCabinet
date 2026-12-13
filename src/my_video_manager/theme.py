"""네이티브 재생·셸·트레이의 테마. 웹 토큰을 단일 원본으로 쓴다."""

import logging
from pathlib import Path

from PySide6.QtGui import QColor, QFont, QFontDatabase, QPalette

from .web_tokens import type_roles, web_tokens

logger = logging.getLogger(__name__)

# 웹과 네이티브 재생의 단일 원본.
_WEB = web_tokens()
PLAYBACK_COLORS = _WEB["colors"]
# 토큰 font-sans의 첫 이름은 번들 글꼴, 둘째 이름은 대체 글꼴(맑은 고딕)이다.
BUNDLED_FONT, FALLBACK_FONT = (name.strip().strip('"') for name in _WEB["typography"]["font-sans"].split(",")[:2])
# Qt는 웹 번들의 woff2를 읽지 못해 웹 빌드가 같은 글꼴의 정적 TrueType을 굵기별로 이 폴더에 둔다(frontend/vite.config.ts).
QT_FONT_DIRECTORY = Path(__file__).with_name("web") / "qt-fonts"
QT_FONT_FILES = tuple(f"{BUNDLED_FONT}-{stem}.ttf" for stem in _WEB["bundled-font"]["weights"].values())
# 글자 역할(크기·줄 높이·굵기·자간). 웹 text-<역할> 유틸리티와 같은 원본이다.
TYPE_ROLES = type_roles(_WEB)
# 번들 글꼴을 등록하기 전과 등록에 실패했을 때는 대체 글꼴만 쓴다. 등록하면 웹처럼 번들 글꼴 뒤에 대체 글꼴을 둔다.
_font_families = [FALLBACK_FONT]


def playback_pixels(group, name):
    """웹의 rem 값을 Qt 논리 픽셀로 변환한다(CSS 기본 1rem = 16px)."""
    return round(float(_WEB[group][name].removesuffix("rem")) * 16)


def playback_font(size="text-sm"):
    font = QFont()
    font.setFamilies(_font_families)
    font.setPixelSize(playback_pixels("typography", size))
    return font


def role_pixels(role, field):
    """역할 토큰의 rem 값(크기·줄 높이)을 Qt 논리 픽셀로."""
    return round(float(TYPE_ROLES[role][field].removesuffix("rem")) * 16)


def role_letter_spacing(role):
    """역할 토큰의 자간(em)을 그 역할 크기의 픽셀로. Qt 스타일시트에는 자간 속성이 없어 글꼴에 둔다."""
    return float(TYPE_ROLES[role]["letter-spacing"].removesuffix("em")) * role_pixels(role, "size")


def set_type_role(widget, role):
    """위젯 글자를 역할 토큰으로 맞춘다. 크기·굵기는 스타일시트의 typeRole 규칙이, 자간은 위젯 글꼴이 맡는다."""
    widget.setProperty("typeRole", role)
    font = widget.font()
    font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, role_letter_spacing(role))
    widget.setFont(font)


def set_tabular_numbers(widget):
    """숫자를 모두 같은 폭으로 그린다(웹 tabular-nums). 계속 바뀌는 시각 표시가 숫자마다 폭이 달라 흔들리지 않게 한다."""
    font = widget.font()
    font.setFeature(QFont.Tag("tnum"), 1)
    widget.setFont(font)


def _type_role_rules():
    return "".join(f"""
    *[typeRole="{role}"] {{ font-size: {role_pixels(role, 'size')}px; font-weight: {values['weight']}; }}"""
                   for role, values in TYPE_ROLES.items())


def playback_stylesheet():
    c = PLAYBACK_COLORS
    radius = playback_pixels("layout", "radius") // 2
    # 웹 rounded-md·rounded-sm(--radius에서 2px·4px 뺀 값).
    radius_md, radius_sm = playback_pixels("layout", "radius") - 2, playback_pixels("layout", "radius") - 4
    spacing = playback_pixels("layout", "spacing")
    return f"""
    QWidget {{ color: {c['foreground']}; background: {c['background']};
        font-family: {', '.join(f'"{name}"' for name in _font_families)};
        font-size: {playback_pixels('typography', 'text-sm')}px; }}
    QLabel {{ background: transparent; }}
    QWidget#playbackHeader, QWidget#playbackBar, QWidget#playbackHighlights {{ background: {c['card']}; }}
    QWidget#playbackControls {{ background: transparent; }}
    QWidget#playbackHelp, QMessageBox {{ background: {c['popover']}; }}
    QWidget#playbackHeader {{ border-bottom: 1px solid {c['border']}; }}
    QWidget#playbackBar {{ border-top: 1px solid {c['border']}; }}
    QWidget#playbackHighlights {{ border-left: 1px solid {c['border']}; }}
    QWidget#playbackHelp {{ border: 1px solid {c['border']}; border-radius: {radius}px; }}
    QLabel[playbackRole="muted"] {{ color: {c['muted-foreground']}; }}
    QLabel[playbackRole="warning"] {{ color: {c['status-warning']}; }}
    QPushButton, QToolButton {{ background: {c['secondary']}; color: {c['foreground']};
        border: 1px solid {c['input']}; border-radius: {radius}px;
        padding: {spacing}px {spacing * 2}px; }}
    /* 1100 폭의 가장 넓은 조작 줄은 글자를 줄이고 간격을 좁혀도 넘치면 단추 안 좌우 여백을 줄인다(fit_controls). */
    QToolButton[tightPadding="true"] {{ padding: {spacing}px {spacing}px; }}
    QPushButton:hover, QToolButton:hover {{ border-color: {c['muted-foreground']}; }}
    QPushButton:checked, QToolButton:checked {{ background: {c['accent']}; color: {c['primary-text']}; }}
    /* 누르는 동안은 선택 면(accent)이다. 올림(테두리)·초점(ring 테두리)과 구별된다. */
    QPushButton:pressed, QToolButton:pressed {{ background: {c['accent']}; }}
    QPushButton:focus, QToolButton:focus, QAbstractItemView:focus {{ border: 2px solid {c['ring']}; }}
    /* 재생 머리글·조작 줄 단추는 테두리 없는 고스트 단추다. 단추 20여 개가 모두 상자로 그려지면 영상보다 틀이 먼저 보인다.
       쉬는 면은 조작 줄과 같고, 호버는 muted, 켜짐·누름은 accent, 키보드 초점은 ring 테두리다. 묶음은 구분선이 나눈다. */
    QWidget#playbackHeader QPushButton, QWidget#playbackBar QToolButton {{
        background: transparent; border: 1px solid transparent; }}
    QWidget#playbackHeader QPushButton:hover, QWidget#playbackBar QToolButton:hover {{
        background: {c['muted']}; border-color: transparent; }}
    QWidget#playbackHeader QPushButton:checked, QWidget#playbackBar QToolButton:checked {{
        background: {c['accent']}; color: {c['primary-text']}; }}
    QWidget#playbackHeader QPushButton:pressed, QWidget#playbackBar QToolButton:pressed {{ background: {c['accent']}; }}
    QWidget#playbackHeader QPushButton:focus, QWidget#playbackBar QToolButton:focus {{
        border: 2px solid {c['ring']}; }}
    /* 목록을 여는 단추(속도·음량·메뉴)의 구석 화살표는 그리지 않는다. 단추 글자와 툴팁이 목록을 연다고 알린다. */
    QWidget#playbackBar QToolButton::menu-indicator {{ image: none; width: 0px; }}
    QFrame#playbackDivider {{ background: {c['border']}; border: 0; }}
    QListWidget {{ background: {c['card']}; border: 2px solid transparent; outline: none; }}
    QMenu {{ background: {c['popover']}; color: {c['popover-foreground']}; border: 1px solid {c['border']}; }}
    QMenu::item:selected {{ background: {c['accent']}; border-left-color: {c['ring']}; }}
    /* 트레이 메뉴는 웹 드롭다운 메뉴와 같은 모양이다. 둥근 판(radius-md) 안쪽 4px 여백, 둥근 고른 항목(radius-sm),
       보조색 아이콘, 판 끝까지 닿지 않는 구분선. 키·대기열 상태는 항목 오른쪽 단축키 칸에 줄 맞춰 선다. */
    QMenu#trayMenu {{ border-radius: {radius_md}px; padding: {spacing}px; min-width: {spacing * 52}px; }}
    QMenu#trayMenu::item {{ padding: {spacing + 2}px {spacing * 4}px {spacing + 2}px {spacing * 2}px;
        border-radius: {radius_sm}px; background: transparent; }}
    QMenu#trayMenu::item:selected {{ background: {c['accent']}; color: {c['accent-foreground']}; }}
    QMenu#trayMenu::item:disabled {{ color: {c['muted-foreground']}; }}
    QMenu#trayMenu::separator {{ height: 1px; background: {c['border']}; margin: {spacing}px {spacing * 2}px; }}
    QScrollBar {{ background: {c['card']}; }}
    QScrollBar::handle {{ background: {c['border']}; }}
    QScrollBar::handle:hover {{ background: {c['muted-foreground']}; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background: {c['card']}; }}
    QWidget#videoSurface {{ background: {VIDEO_BACKGROUND}; border: 0; }}
    /* 영상 위에 뜨는 오프닝·엔딩 건너뛰기 단추. 밝은 장면에서도 테두리로 영상과 구별된다. */
    QPushButton#segmentSkip {{ background: {c['popover']}; color: {c['popover-foreground']};
        border: 1px solid {c['muted-foreground']}; padding: {spacing * 2}px {spacing * 3}px;
        font-size: {playback_pixels('typography', 'text-base')}px; }}
    QPushButton#segmentSkip:hover {{ border-color: {c['foreground']}; }}
    {_type_role_rules()}
    """

VIDEO_BACKGROUND = '#000000'


def apply_theme(app):
    """셸·트레이 메뉴와 공용 네이티브 경고에 웹 색과 글꼴을 적용한다."""
    if app.property('darkThemeApplied'):
        return
    app.setStyle('Fusion')
    colors = PLAYBACK_COLORS
    palette = QPalette()
    for role, token in {
        QPalette.ColorRole.Window: 'background', QPalette.ColorRole.WindowText: 'foreground',
        QPalette.ColorRole.Base: 'card', QPalette.ColorRole.Text: 'foreground',
        QPalette.ColorRole.Button: 'secondary', QPalette.ColorRole.ButtonText: 'foreground',
        QPalette.ColorRole.ToolTipBase: 'popover', QPalette.ColorRole.ToolTipText: 'popover-foreground',
        QPalette.ColorRole.Highlight: 'primary', QPalette.ColorRole.HighlightedText: 'primary-foreground',
        QPalette.ColorRole.PlaceholderText: 'muted-foreground',
    }.items():
        palette.setColor(role, QColor(colors[token]))
    app.setPalette(palette)
    app.setFont(playback_font())
    app.setStyleSheet(playback_stylesheet())
    app.setProperty('darkThemeApplied', True)


def use_bundled_font(app):
    """번들 글꼴을 Qt 글꼴 데이터베이스에 등록해 재생 화면·트레이 메뉴·공용 경고에 쓴다.

    실패가 앱 로그에 남도록 앱 로그 설정 뒤(창을 만들 때) 부른다. 굵기 하나라도 파일이 없거나
    읽지 못하면 등록한 것도 되돌리고 대체 글꼴을 유지한다. 앱 시작은 막지 않는다.
    """
    global _font_families
    if _font_families[0] == BUNDLED_FONT:
        return True
    registered = []
    for name in QT_FONT_FILES:
        path = QT_FONT_DIRECTORY / name
        font_id = QFontDatabase.addApplicationFont(str(path))
        if font_id >= 0:
            registered.append(font_id)
        if font_id < 0 or BUNDLED_FONT not in QFontDatabase.applicationFontFamilies(font_id):
            for registered_id in registered:
                QFontDatabase.removeApplicationFont(registered_id)
            reason = '파일 없음' if not path.is_file() else '읽을 수 없는 글꼴'
            logger.warning('번들 글꼴을 등록하지 못해 %s로 표시합니다(%s): %s', FALLBACK_FONT, reason, path)
            return False
    _font_families = [BUNDLED_FONT, FALLBACK_FONT]
    if app.property('darkThemeApplied'):
        app.setFont(playback_font())
        app.setStyleSheet(playback_stylesheet())
    return True
