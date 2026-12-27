"""닫을 때의 라이브러리 화면을 저장해 두었다가 다음 시작 때 주 창보다 먼저 보여 준다(#518).

시작에서 가장 긴 단계는 웹 셸 로드다(#493 측정). 코어와 웹 셸을 기다리는 동안 지난 목록 그림을 테두리 없는
별도 창으로 같은 자리에 띄우고, 주 창은 저장한 위치·크기로 연다. 그림 창은 입력을 받지 않고 주 창 위에 머물다가
첫 목록이 그려지면 걷힌다.

- 그림은 라이브러리 탭이 보이는 채로 창을 닫거나(트레이로 숨김) 완전 종료할 때만 찍는다. 다른 화면이면 지운다.
- 긴급 탈출로 숨기면 그림을 지운다. 그 뒤 완전 종료해도 다음 시작에 그림이 보이지 않는다.
- 백업 복원이 예약된 채 끄면 그림을 지운다. 그림은 데이터 폴더에만 두고 백업에 넣지 않는다.
"""

import base64
import functools
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from . import startup_timing
from .managed_paths import write_text_atomically

PICTURE = 'last-screen.png'
STATE = 'last-screen.json'
REVOKED = 'last-screen.revoked'
VERSION = 1
# 첫 목록 알림이 끝내 오지 않아도(웹 로드 실패 등) 지난 그림이 실제 화면을 가리지 않게 하는 상한.
COVER_TIMEOUT_MS = 10_000
# 화면 배율 반올림으로 생기는 웹 셸 자리의 작은 차이는 같은 자리로 본다.
ALIGN_TOLERANCE = 2
# 주 창을 띄운 직후의 활성화는 한 박자 늦게 도착한다. 이만큼 지나도 앱이 비활성이면(켜자마자 다른 창을 누름)
# 맨 위에 뜬 그림을 다른 앱 위에 남기지 않는다.
INACTIVE_GRACE_MS = 500

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Saved:
    """저장한 창 위치와 그림. rect는 웹 셸의 화면 좌표(논리 px), ratio는 그림의 화면 배율이다."""
    geometry: bytes
    picture: Path | None
    rect: tuple[int, int, int, int] | None
    ratio: float | None


def read(directory: Path) -> Saved | None:
    """저장한 상태. 없거나 읽을 수 없으면 None, 그림이 없거나 맞지 않으면 그림 없이 돌려준다."""
    try:
        state = json.loads((Path(directory) / STATE).read_text(encoding='utf-8'))
        if state.get('version') != VERSION:
            return None
        geometry = base64.b64decode(state['geometry'], validate=True)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return None
    picture = Path(directory) / PICTURE
    rect, ratio = state.get('rect'), state.get('ratio')
    # QRect의 정수 범위나 float 변환 범위를 벗어난 그림은 버리되 창 위치는 살린다.
    valid = (isinstance(rect, list) and len(rect) == 4
             and all(type(value) is int and -(2 ** 31) <= value < 2 ** 31 for value in rect)
             and rect[2] > 0 and rect[3] > 0 and type(ratio) in (int, float)
             and 0 < ratio <= sys.float_info.max and picture.is_file())
    if not valid or (picture.parent / REVOKED).exists():
        return Saved(geometry, None, None, None)
    return Saved(geometry, picture, tuple(rect), float(ratio))


def _write_state(directory, geometry, **picture):
    state = {'version': VERSION, 'geometry': base64.b64encode(geometry).decode('ascii'), **picture}
    write_text_atomically(directory / STATE, json.dumps(state))


def _remove_pictures(directory):
    for name in (PICTURE, PICTURE + '.tmp'):
        for attempt in range(3):
            try:
                (directory / name).unlink(missing_ok=True)
                break
            except OSError:
                if attempt == 2:
                    log.exception('지난 화면 그림을 지우지 못함')
                else:
                    time.sleep(0.01)


def forget_picture(directory: Path, geometry=None):
    """PNG가 잠겨도 다음 시작 때 보이지 않게 먼저 JSON에서 그림 정보를 뺀다."""
    directory = Path(directory)
    try:
        if geometry is None and (directory / STATE).exists():
            saved = read(directory)
            geometry = saved.geometry if saved is not None else b''
        if geometry is not None:
            _write_state(directory, geometry)
    except OSError:
        # JSON도 잠겼으면 새 그림과 상태를 모두 저장할 때까지 표시를 막는다.
        log.exception('지난 화면 그림 참조를 지우지 못함')
        try:
            (directory / REVOKED).touch()
        except OSError:
            log.exception('지난 화면 표시 금지 파일을 만들지 못함')
    _remove_pictures(directory)


def forget_shown(window):
    """창이 보이던 화면을 숨겨야 할 때(긴급 탈출) 부른다. 저장한 그림을 지운다."""
    try:
        directory = _directory(window)
    except Exception:
        log.exception('지난 화면 그림 위치를 찾지 못함')
        return
    forget_picture(directory)


def _directory(window) -> Path:
    return window.core.database.parent


def _picture_allowed(window) -> bool:
    host = window.web_host
    return (not window.isMinimized()
            and window.pages.currentWidget() is host and not host.return_pending
            and host.active_tab == 'library' and not host.dialogs.blocks_shell_actions
            and not window.core.has_pending_backup_restore())


class Snapshot:
    """창을 숨기기 직전에 찍은 상태. 파일 쓰기(PNG 인코딩)는 창을 숨긴 뒤 write()에서 한다."""

    def __init__(self, directory, geometry, image=None, rect=None, ratio=None):
        self.directory, self.geometry = Path(directory), geometry
        self.image, self.rect, self.ratio = image, rect, ratio

    def write(self):
        if self.image is None:
            forget_picture(self.directory, self.geometry)
            return
        try:
            picture = self.directory / PICTURE
            staged = self.directory / (PICTURE + '.tmp')
            # 중단된 저장의 임시 이름이 다른 파일과 연결돼 있어도 그 파일을 덮어쓰지 않는다.
            staged.unlink(missing_ok=True)
            if not self.image.save(str(staged), 'PNG'):
                raise OSError(f'{staged}에 그림을 저장하지 못했습니다.')
            os.replace(staged, picture)
            _write_state(self.directory, self.geometry, rect=list(self.rect), ratio=self.ratio)
            (self.directory / REVOKED).unlink(missing_ok=True)
        except Exception:
            log.exception('지난 화면을 저장하지 못함')
            forget_picture(self.directory, self.geometry)


def snapshot(window) -> Snapshot | None:
    """이미 숨은 창만 그대로 둔다. 전체 화면은 이전 창 위치만 남기고 그림을 폐기한다."""
    directory = _directory(window)
    geometry = None
    try:
        if not window.isVisible():
            return None
        if window.isFullScreen():
            return Snapshot(directory, None)
        geometry = bytes(window.saveGeometry())
        if not _picture_allowed(window):
            return Snapshot(directory, geometry)
        host = window.web_host
        image = host.current_frame()
        if image is None:
            return Snapshot(directory, geometry)
        from PySide6.QtCore import QPoint
        origin = host.mapToGlobal(QPoint(0, 0))
        # 그림 자체의 배율 정보는 렌더러마다 다를 수 있어 창이 놓인 화면의 배율을 남긴다.
        return Snapshot(directory, geometry, image, (origin.x(), origin.y(), host.width(), host.height()),
                        host.devicePixelRatioF())
    except Exception:
        log.exception('지난 화면을 찍지 못함')
        return Snapshot(directory, geometry)


def restore_geometry(window, directory: Path):
    """저장한 창 위치·크기로 연다. 그 화면이 없어졌으면 Qt가 보이는 화면 안으로 옮긴다."""
    saved = read(directory)
    if saved is not None:
        from PySide6.QtCore import QByteArray
        window.restoreGeometry(QByteArray(saved.geometry))


def show_cover(directory: Path):
    """저장한 그림을 같은 자리에 띄우고 한 번 그린다. 보일 수 없으면 None."""
    try:
        saved = read(directory)
        if saved is None or saved.picture is None:
            _remove_pictures(Path(directory))
            return None
        from PySide6.QtCore import QRect
        from PySide6.QtGui import QGuiApplication, QPixmap
        rect = QRect(*saved.rect)
        screen = QGuiApplication.screenAt(rect.center())
        # 그 자리에 화면이 없거나 배율이 바뀌었으면 그림이 어긋나므로 보이지 않는다. 창이 화면 밖으로 조금
        # 나가 있던 것은 그대로 둔다(주 창도 같은 자리로 열린다). 어긋남은 주 창을 띄운 뒤 follow()가 다시 본다.
        if screen is None or abs(screen.devicePixelRatio() - saved.ratio) > 0.01:
            return None
        pixmap = QPixmap(str(saved.picture))
        if pixmap.isNull():
            return None
        pixmap.setDevicePixelRatio(saved.ratio)
        cover = StartupCover(pixmap, rect)
        cover.start()
        return cover
    except Exception:
        log.exception('지난 화면을 띄우지 못함')
        return None


@functools.cache
def _cover_class():
    from .app_events import AppEventFilter
    from PySide6.QtCore import QEvent, QEventLoop, QObject, QPoint, QRect, Qt, QTimer
    from PySide6.QtGui import QPainter, QRasterWindow
    from PySide6.QtWidgets import QApplication

    class Surface(QRasterWindow):
        """그림만 그리는 창. 위젯이 아닌 독립 raster 창이다(ADR-0004의 위젯 경계 밖)."""

        def __init__(self, owner, rect):
            super().__init__()
            self.owner = owner
            self.setObjectName('last-screen-cover')
            # 주 창을 만드는 동안 이벤트 루프가 멎어도 다른 앱으로 전환할 수 있게 전역 최상단은 쓰지 않는다.
            self.setFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                          | Qt.WindowType.WindowDoesNotAcceptFocus | Qt.WindowType.WindowTransparentForInput
                          | Qt.WindowType.NoDropShadowWindowHint)
            self.setGeometry(rect)

        def paintEvent(self, event):
            painter = QPainter(self)
            try:
                painter.drawPixmap(QRect(0, 0, self.width(), self.height()), self.owner.pixmap)
            finally:
                painter.end()
            self.owner.painted()

    class Cover(QObject):
        """지난 그림 창. 주 창보다 위에 두고 입력은 아래로 흘려보낸다."""

        def __init__(self, pixmap, rect):
            super().__init__()
            self.pixmap = pixmap
            self.done = False
            self.marked = False
            self.main = None
            self.load_connection = None
            self.surface = Surface(self, rect)
            self.deadline = QTimer(self)
            self.deadline.setSingleShot(True)
            self.deadline.setInterval(COVER_TIMEOUT_MS)
            self.deadline.timeout.connect(self.finish)

        def start(self):
            self.app_filter = AppEventFilter(self)
            # 앱 비활성화는 위젯에 오지 않는다. 다른 앱으로 넘어가면 그림을 남기지 않는다.
            self.state_connection = QApplication.instance().applicationStateChanged.connect(self.finish_if_inactive)
            self.deadline.start()
            self.surface.show()
            # 이벤트 루프는 주 창을 띄운 뒤에야 돈다. 코어를 여는 동안 보이도록 지금 한 번 그린다.
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

        def painted(self):
            if not self.marked:
                self.marked = True
                startup_timing.mark('cover')

        def follow(self, window):
            """주 창을 띄운 뒤 부른다. 첫 목록이 그려지면 걷는다."""
            if self.done:
                return
            self.main = window
            # 시작 그림이 뜬 뒤 만든 주 창은 아직 초점을 받지 않았어도 이동·숨김을 감지한다.
            self.app_filter.watch_widgets()
            self.restoring_maximized = window.isMaximized()
            if not self.aligned():
                self.finish()
                return
            self.surface.raise_()
            self.load_connection = window.web_host.view.loadFinished.connect(self.load_finished)
            startup_timing.on_first_list(self.finish)
            if QApplication.applicationState() != Qt.ApplicationState.ApplicationActive:
                QTimer.singleShot(INACTIVE_GRACE_MS, self, self.finish_if_inactive)

        def finish_if_inactive(self):
            if QApplication.applicationState() != Qt.ApplicationState.ApplicationActive:
                self.finish()

        def aligned(self):
            host = self.main.web_host
            target = QRect(host.mapToGlobal(QPoint(0, 0)), host.size())
            if self.restoring_maximized:
                # Windows show() 직후에는 네이티브 창만 최대화되고 웹 셸은 아직 일반 크기다.
                # 셸이 따라올 때까지만 실제 창의 클라이언트 영역으로 정렬을 검사한다.
                client = self.main.windowHandle().geometry()
                if target.size() == client.size():
                    self.restoring_maximized = False
                else:
                    target = client
            current = self.surface.geometry()
            if any(abs(a - b) > ALIGN_TOLERANCE for a, b in zip(
                    (target.x(), target.y(), target.width(), target.height()),
                    (current.x(), current.y(), current.width(), current.height()))):
                return False
            if target != current:
                self.surface.setGeometry(target)
            return True

        def load_finished(self, ok):
            if not ok:
                self.finish()

        def eventFilter(self, watched, event):
            if self.done:
                return False
            kind = event.type()
            if watched is self.main:
                if kind in (QEvent.Type.Move, QEvent.Type.Resize) and not self.aligned():
                    self.finish()
                elif kind in (QEvent.Type.Hide, QEvent.Type.Close):
                    self.finish()
                elif kind == QEvent.Type.WindowStateChange:
                    if self.main.isMinimized() or (
                            event.oldState() & Qt.WindowState.WindowMaximized and not self.main.isMaximized()):
                        self.finish()
            if kind in (QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.Wheel):
                # 입력은 실제 화면에서 처리되므로 그 화면을 보인다. 입력 자체는 소비하지 않는다.
                self.finish()
            return False

        def finish(self):
            if self.done:
                return
            self.done = True
            self.deadline.stop()
            QObject.disconnect(self.state_connection)
            self.app_filter.stop()
            if self.load_connection is not None:
                QObject.disconnect(self.load_connection)
                self.load_connection = None
            self.surface.hide()
            self.surface.deleteLater()
            self.deleteLater()

    return Cover


def StartupCover(pixmap, rect):
    return _cover_class()(pixmap, rect)
