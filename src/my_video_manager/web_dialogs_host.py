"""기존 웹 뷰 한 개를 쓰는 모달 층과 숨은 셸의 네이티브 소유 창."""
from time import perf_counter

from PySide6.QtCore import QEvent, QEventLoop, QObject, QThreadPool, QTimer, Qt, Signal, Slot
from PySide6.QtGui import qGray
from PySide6.QtQuickWidgets import QQuickWidget
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QVBoxLayout

from .web_dialogs_bridge import DialogsBridge
from .web_dialogs_models import CONFIRM_ONLY, DialogModel
from .web_dialogs_undo import TagUndo
from .web_json import encode
from .web_return_cover import wait_for_compositor
from .web_return_frame import WebReturnFrame


def has_dialog_frame(image):
    """본문 크기로 옮긴 대화상자의 각진 테두리와 안쪽 여백이 모두 그려졌는지 확인한다."""
    w, h = image.width(), image.height()
    if min(w, h) < 16:
        return False
    # 색이나 배율에 관계없이 위·왼쪽은 같은 테두리, 네 모서리 안쪽은 같은 면이다.
    # 뷰만 먼저 커지면 오른쪽과 아래에 하얀 여백이 남는다.
    edge, face = image.pixel(6, 0), image.pixel(6, 6)
    return (edge != face and edge == image.pixel(0, 6)
            and face == image.pixel(w - 7, 6) == image.pixel(6, h - 7) == image.pixel(w - 7, h - 7))


def has_confirm_frame(image):
    """창 가운데에 뜨는 확인 창의 판과 그 둘레의 빈 바탕이 모두 그려졌는지 확인한다."""
    w, h = image.width(), image.height()
    if min(w, h) < 64:
        return False
    # 일반 대화상자와 달리 창 가장자리까지 빈 바탕이다. 이전 목록이나 대화상자는 여기에 머리글이나 테두리가 있다.
    # 반투명 덮개는 나눠 그린 조각마다 색이 한 단계쯤 다를 수 있어 밝기로 견준다.
    def lighter(x, y):
        return qGray(image.pixel(x, y)) - back

    back = qGray(image.pixel(6, 6))
    if any(abs(lighter(x, y)) > 4 for x, y in (
            (6, 0), (0, 6), (w // 2, 6), (w - 7, 6), (6, h // 2), (w - 7, h // 2), (6, h - 7), (w - 7, h - 7))):
        return False

    def inset(points):
        """가장자리에서 판의 테두리까지의 거리. 판의 그림자는 바탕보다 어두워 건너뛴다."""
        return next((i for i, point in enumerate(points) if lighter(*point) > 8), None)

    # 125%·150%처럼 나누어떨어지지 않는 배율에서는 가운데 놓은 판이 몇 화소 치우친다.
    scale = image.devicePixelRatio()
    slack = round(4 * scale)
    left = inset((x, h // 2) for x in range(w // 2))
    right = inset((w - 1 - x, h // 2) for x in range(w // 2))
    if left is None or right is None or abs(left - right) > slack:
        return False
    # 둥근 모서리와 글자 사이의 안쪽 여백을 세로로 지난다.
    column = left + round(16 * scale)
    top = inset((column, y) for y in range(h // 2))
    bottom = inset((column, h - 1 - y) for y in range(h // 2))
    return top is not None and bottom is not None and abs(top - bottom) <= slack


POINTER_PRESSES = (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick, QEvent.Type.TouchBegin)


class DialogContainer(QDialog):
    presented = Signal(object)

    def __init__(self, owner, *, confirm_only=False):
        super().__init__(owner.window)
        self.owner = owner
        self.confirm_only = confirm_only
        self.renderer = None
        self.setWindowModality(Qt.WindowModality.WindowModal)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.first_frame = None
        self.cleared = False
        self.presentation = None
        self.presented.connect(self.on_presented, Qt.ConnectionType.QueuedConnection)
        self.deadline = QTimer(self)
        self.deadline.setSingleShot(True)
        self.deadline.timeout.connect(self.reveal)
        if QApplication.platformName() in ('windows', 'xcb'):
            # 숨긴 웹 뷰는 그리지 않는다. 실제 창에서 그리되 이전 목록이 보이지 않게 한다.
            self.setWindowOpacity(0)

    def showEvent(self, event):
        super().showEvent(event)
        if self.windowOpacity() == 1 or self.deadline.isActive():
            return
        renderer = self.owner.host.view.findChild(QQuickWidget)
        if renderer is None:
            self.reveal()
            return
        self.renderer = renderer
        renderer.installEventFilter(self)
        self.first_frame = WebReturnFrame(self, renderer, self.frame_ready, ready=self.new_dialog_frame)
        self.deadline.start(3000)
        self.owner.paint_dialog(False)
        self.first_frame.check()

    def eventFilter(self, watched, event):
        """투명한 창도 입력을 받는다. 보이지 않는 단추를 누르거나 확인을 고르지 않게 하고 Esc 취소만 받는다."""
        kind = event.type()
        return kind in POINTER_PRESSES or (self.confirm_only and kind == QEvent.Type.KeyPress
                                           and event.key() != Qt.Key.Key_Escape)

    def new_dialog_frame(self, image):
        # 직전 대화상자의 그림이 웹 뷰에 남아 있을 수 있고, 같은 대화상자를 다시 열면 새 그림이 그것과
        # 화소까지 같다. 그래서 대화상자가 없는 화면을 한 번 본 다음에 그리게 하고 그 그림을 기다린다.
        if image.isNull():
            return False
        drawn = (has_confirm_frame if self.confirm_only else has_dialog_frame)(image)
        if self.cleared:
            return drawn
        if not drawn:
            self.cleared = True
            self.owner.paint_dialog(True)
        return False

    def frame_ready(self, image):
        self.first_frame = None
        if image.isNull() or QApplication.platformName() != 'windows':
            self.repaint()
            self.reveal()
            return
        # 웹 텍스처에 새 창이 그려져도 바탕 화면에는 이전 목록이 남아 있을 수 있다.
        # 투명한 동안 새 화면을 제출하고 Windows 합성 뒤에만 창을 드러낸다.
        self.presentation = token = object()
        self.repaint()

        def wait():
            wait_for_compositor()
            try:
                self.presented.emit(token)
            except RuntimeError:
                pass  # 대기 중 대화상자가 닫혔다.

        QThreadPool.globalInstance().start(wait)

    @Slot(object)
    def on_presented(self, token):
        if token is self.presentation:
            self.reveal()

    def hideEvent(self, event):
        self.cancel_frame()
        super().hideEvent(event)

    def cancel_frame(self):
        self.deadline.stop()
        self.presentation = None
        self.cleared = False
        if self.first_frame is not None:
            self.first_frame.cancel()
            self.first_frame = None
        renderer, self.renderer = self.renderer, None
        if renderer is not None:
            try:
                renderer.removeEventFilter(self)
            except RuntimeError:
                pass  # 렌더러가 먼저 사라졌다.

    def reveal(self, *_):
        self.cancel_frame()
        self.owner.paint_dialog(True)
        self.setWindowOpacity(1)

    def reject(self):
        self.owner.pop()

    def keyPressEvent(self, event):
        # Esc/Enter는 IME 조합 여부를 아는 React가 처리한다.
        event.ignore()


class WebDialogs(QObject):
    def __init__(self, host):
        super().__init__(host)
        self.host, self.window, self.core = host, host.window, host.core
        self.bridge = DialogsBridge(self)
        self.stack = []
        self.tag_undo = TagUndo(self)
        self.loop = None
        self.container = None
        self.result = 0
        self.moving = False
        self.web_modal = False
        self.native_busy = False
        self.metrics = []
        self.last_payload = None
        self.content_size = (640, 320)
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self.publish)
        # 대화상자 루프가 도는 동안만 확인한다. 열기 직후(루프 시작 전)에 닫아 루프가 멈추지 않게 한다.
        self.timer.timeout.connect(self.close_expired)
        self.window.clis.changed.connect(self.publish_translation)
        self.window.gemma.changed.connect(self.publish_translation)
        self.window.pages.currentChanged.connect(self.sync_container)
        self.window.pages.currentChanged.connect(self.reset_web_modal)
        self.window.pages.currentChanged.connect(lambda *_: self.loop is not None and self.loop.isRunning()
                                                 and self.close_expired())
        self.host.view.loadStarted.connect(self.reset_web_modal)
        self.host.bridge.shellChanged.connect(self.reset_web_modal)

    @property
    def active(self):
        return bool(self.stack)

    @property
    def blocks_shell_actions(self):
        return self.active or self.web_modal

    def publish_translation(self, *_):
        if self.active and self.stack[-1].kind == 'translation':
            self.publish()

    def reset_web_modal(self, *_):
        self.web_modal = False
        self.sync_shortcut()

    def sync_shortcut(self):
        # QShortcut도 활성 상태에서는 키를 소비하므로 모달 중에는 동작을 비활성화한다.
        self.window.fullscreen_settings_shortcut.setEnabled(self.window.isFullScreen() and not self.blocks_shell_actions)

    def snapshot(self):
        return {'dialog': self.stack[-1].snapshot() if self.stack else None, 'tag_undo': self.tag_undo.data()}

    def close_expired(self, *_):
        """기대는 상태가 사라진 대화상자(재생이 끝난 뒤의 범위 고르기)를 닫는다. 위 대화상자부터 닫는다."""
        while self.stack and self.stack[-1].expired:
            self.pop()

    def publish(self):
        self.sync_shortcut()
        payload = encode(self.snapshot())
        if payload != self.last_payload:
            self.last_payload = payload
            self.bridge.dialogsChanged.emit(payload)

    def push(self, kind, **context):
        self.stack.append(DialogModel(self, kind, **context))
        self.publish()
        if self.container:
            self.container.setWindowTitle(self.stack[-1].snapshot()['title'])

    def run(self, kind, **context):
        if self.active:
            raise RuntimeError('대화상자 작업이 이미 진행 중입니다.')
        if self.host._load_failed:
            return 0
        self.result = 0
        self.loop = QEventLoop(self)
        try:
            self.push(kind, **context)
            self.timer.start()
            self.sync_container()
            if self.active:
                self.loop.exec()
            return self.result
        finally:
            self.timer.stop()
            self.cancel_work()
            self.stack.clear()
            self.moving = False
            try:
                self.attach()
                self.publish()
            finally:
                self.loop.deleteLater()
                self.loop = None
                QTimer.singleShot(0, self.restore_focus)

    def abort_on_load_failure(self):
        self.moving = False
        while self.stack:
            self.pop()

    def sync_container(self, *_):
        if self.window.logical_page() is self.host:
            self.attach()
            self.restore_page()
            return
        if not self.active or self.container or self.moving:
            return
        if self.host._load_failed:
            self.abort_on_load_failure()
            return
        if not self.host._document_loaded or not self.window.isVisible():
            return
        self.moving = True
        started = perf_counter()

        def finish_sync(applied):
            if not applied or not self.host._document_loaded:
                self.moving = False
                return
            self.detach(started)

        self.host.engine_page.runJavaScript("""(() => {
            const root = document.getElementById('root');
            if (!root) return false;
            window.mvmDialogScroll = Array.from(document.querySelectorAll('#root *'))
                .filter(e => e.scrollTop || e.scrollLeft).map(e => [e, e.scrollTop, e.scrollLeft]);
            if (!window.mvmDialogRootStyle) {
                window.mvmDialogRootStyle = [root, root.getAttribute('style')];
                const rect = root.getBoundingClientRect();
                Object.assign(root.style, {width: `${rect.width}px`, height: `${rect.height}px`, position: 'absolute'});
            }
            // 재생 중 주 창을 줄여도 숨은 뷰의 크기는 그대로다. 대화상자는 열 때마다
            // 현재 주 창 안에 맞춰야 오른쪽 아래의 닫기·저장 단추까지 보인다.
            document.documentElement.style.setProperty('--dialog-max-width', '%dpx');
            document.documentElement.style.setProperty('--dialog-max-height', '%dpx');
            // 창으로 옮긴 첫 화면에도 뒤의 목록이 노출되지 않게 분리 응답 전에 가린다.
            root.style.visibility = 'hidden';
            document.documentElement.dataset.dialogContainer = 'true';
            return true;
        })()""" % (self.window.width(), self.window.height()),
            finish_sync)

    def detach(self, started):
        detached = perf_counter()
        self.moving = False
        # 목록 복귀 중에는 마지막 영상 프레임이 아직 앞에 있다. 늦은 분리 응답으로
        # 이미 복원한 웹 페이지를 다시 숨기면 대화상자를 닫은 뒤 빈 화면만 남는다.
        returning = self.window.logical_page() is self.host
        if not self.active or self.container or returning:
            if not self.container:
                self.restore_page()
            return
        self.container = DialogContainer(self, confirm_only=self.stack[-1].kind in CONFIRM_ONLY)
        self.container.setWindowTitle(self.stack[-1].snapshot()['title'])
        self.resize_container(*self.content_size)
        self.host.layout().removeWidget(self.host.view)
        self.container.layout().addWidget(self.host.view)
        self.host.view.show()
        # 긴급 탈출로 창이 숨은 뒤 늦게 온 응답이면 감춘 채 만들고 복귀 때 보인다.
        self.show_container()
        self.host.view.setFocus()
        self.metrics.append({'detach_ms': (perf_counter() - started) * 1000,
                             'scroll_capture_callback_ms': (detached - started) * 1000,
                             'native_reparent_layout_ms': (perf_counter() - detached) * 1000})

    def paint_dialog(self, visible):
        """웹 화면의 대화상자를 그리거나 지운다. 배치와 초점은 그대로다."""
        self.host.engine_page.runJavaScript(
            "document.body.style.removeProperty('opacity')" if visible else "document.body.style.opacity = '0'")

    def show_container(self):
        """옮겨 띄운 대화상자를 창 위에 보인다. 창이 숨어 있으면 감춘 채 둔다."""
        if not self.window.isVisible():
            return
        if self.container:
            # QDialog는 보일 때 자기 초점 위젯에 Tab으로 들어온 초점 이벤트를 보낸다. 웹 뷰가 받으면 Tab 이동으로 여겨
            # 입력하던 칸의 초점을 문서의 첫 칸으로 옮긴다. 보이는 동안만 대화상자가 초점 위젯이 되어 대신 받는다.
            self.container.setFocus()
            self.container.show()
            self.host.view.setFocus()
            self.container.raise_()
            self.container.activateWindow()
        elif self.active:
            self.sync_container()

    def hide_for_emergency(self):
        """긴급 탈출: 옮겨 띄운 대화상자를 창과 함께 감춘다. 대화상자 작업과 입력 내용은 그대로 둔다."""
        if self.container:
            self.container.hide()

    def resize_container(self, width, height):
        self.content_size = (width, height)
        if self.container:
            self.container.resize(max(1, min(width, self.window.width())), max(1, min(height, self.window.height())))
            self.container.move(self.window.frameGeometry().center() - self.container.rect().center())

    def cancel_work(self):
        """열린 창들이 뒤에서 하던 계산(비슷한 영상 찾기)을 취소한다."""
        for frame in self.stack:
            frame.dispose()

    def pop(self, accepted=False):
        if not self.stack:
            return
        self.stack.pop().dispose()
        if self.stack:
            self.publish()
            return
        self.result = int(accepted)
        self.timer.stop()
        self.publish()
        self.attach()
        if self.loop:
            self.loop.quit()
        QTimer.singleShot(0, self.restore_focus)

    def attach(self):
        started = perf_counter()
        if self.container:
            container, self.container = self.container, None
            container.hide()
            self.paint_dialog(True)
            container.layout().removeWidget(self.host.view)
            self.host.layout().addWidget(self.host.view)
            self.host.layout().activate()
            self.host.view.resize(self.host.contentsRect().size())
            self.host.view.show()
            container.deleteLater()
            if self.window.logical_page() is self.host:
                self.restore_page()
            else:
                # 숨은 호스트는 Qt 레이아웃을 아직 확정하지 않는다. 실제로 보일 때까지
                # 페이지 크기를 유지해야 다음 모달에서도 가상 격자가 축소되지 않는다.
                self.host.engine_page.runJavaScript("delete document.documentElement.dataset.dialogContainer")
            self.metrics.append({'attach_ms': (perf_counter() - started) * 1000})

    def restore_page(self):
        self.host.engine_page.runJavaScript("""{
                delete document.documentElement.dataset.dialogContainer;
                document.documentElement.style.removeProperty('--dialog-max-width');
                document.documentElement.style.removeProperty('--dialog-max-height');
                if (window.mvmDialogRootStyle) {
                    const [root, style] = window.mvmDialogRootStyle;
                    if (style === null) root.removeAttribute('style'); else root.setAttribute('style', style);
                    delete window.mvmDialogRootStyle;
                }
            }
            requestAnimationFrame(() => requestAnimationFrame(() => {
                for (const [e, top, left] of window.mvmDialogScroll || []) {
                    if (e.isConnected) { e.scrollTop = top; e.scrollLeft = left; }
                }
                delete window.mvmDialogScroll;
            }))""")

    def restore_focus(self):
        if self.active:
            return
        self.window.activateWindow()
        if self.window.pages.currentWidget() is self.window.playback_page:
            self.window.playback_page.focus_content()
        elif self.window.pages.currentWidget() is self.host:
            self.host.view.setFocus()
        else:
            self.window.pages.currentWidget().focus_content()

    def act(self, identifier, action, data):
        if self.native_busy:
            raise ValueError('파일 대화상자를 먼저 닫으세요.')
        if not self.stack or self.stack[-1].identifier != identifier:
            raise ValueError('대화상자가 바뀌었습니다. 현재 내용을 확인하세요.')
        try:
            self.stack[-1].act(action, data)
        finally:
            # 중첩 대화상자(모든 태그 관리)의 변경도 아래 태그 편집이 다시 세게 한다.
            for frame in self.stack:
                frame.tag_usage = None
        self.publish()

    def save_export(self, export):
        # WebChannel 응답을 먼저 돌려주고 Windows 기본 저장 창을 연다.
        self.native_busy = True
        frame = self.stack[-1]
        def save():
            parent = self.container or self.window
            try:
                path, _ = QFileDialog.getSaveFileName(parent, 'SRT 저장', str(export.default_path), 'SRT 자막 (*.srt)')
                if path:
                    self.core.write_subtitle_export(export, path)
                    frame.message = ''
            except Exception as error:
                frame.message = f'SRT 저장 실패: {error}'
            finally:
                self.native_busy = False
                self.publish()
                self.host.view.setFocus()
        QTimer.singleShot(0, save)

    def pick_model(self, done):
        """Gemma 로컬에 쓸 .gguf를 고르는 창. 고르면 done(경로)를 부른다."""
        self.native_busy = True
        def pick():
            try:
                path, _ = QFileDialog.getOpenFileName(self.container or self.window, '모델 파일 고르기', '',
                                                      'GGUF 모델 (*.gguf)')
                if path:
                    done(path)
            finally:
                self.native_busy = False
                self.publish()
                self.host.view.setFocus()
        QTimer.singleShot(0, pick)


def web_dialogs(parent):
    """진입 함수의 부모 사슬에서 업무 대화상자를 소유하는 웹 셸을 찾는다."""
    node = parent
    while node is not None:
        host = getattr(node, 'web_host', None)
        if host is not None:
            return host.dialogs
        node = node.parent()
    raise RuntimeError('업무 대화상자를 열 웹 셸이 없습니다.')
