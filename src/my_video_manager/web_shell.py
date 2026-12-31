"""페이지 구현과 독립적인 단일 웹 셸 호스트."""

import os
import json
import sqlite3
from pathlib import Path

from PySide6.QtCore import QLocale, QPoint, QUrl, Signal, Qt, QTimer
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout, QLabel, QStackedLayout
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import (QWebEnginePage, QWebEngineProfile, QWebEngineScript, QWebEngineSettings,
                                      QWebEngineUrlRequestInterceptor)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtQuickWidgets import QQuickWidget

from .web_library_data import thumbnail_video_id
from .web_json import encode
from .web_shell_bridge import ShellBridge
from .web_contract import CONTRACTS, TABS
from .web_tokens import web_tokens
from .web_update_data import shell_update_data, update_install_data
from .web_thumbnail import ThumbnailHandler, register_thumbnail_scheme
from .web_return_frame import WebReturnFrame, has_frame_content
from .web_return_cover import WebReturnCover
from .web_highlight_undo import HighlightUndo


_RETURN_TIMEOUT_MS = 3000
_THROTTLED_FRAME_MS = 1000


def use_korean_locale():
    """화면 언어를 한국어로 고정한다(#232).

    웹 엔진은 처음 뜰 때의 QLocale로 화면 언어를 정하고, 날짜 입력 칸은 그 언어의 연·월·일 순서를 따른다.
    Windows 표시 언어가 영어면 `mm/dd/yyyy`가 되므로 웹 엔진보다 먼저 정한다.
    """
    QLocale.setDefault(QLocale(QLocale.Language.Korean, QLocale.Country.SouthKorea))


class ShellWebEnginePage(QWebEnginePage):
    def __init__(self, profile, parent, entry):
        super().__init__(profile, parent)
        self.entry = entry

    def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
        # WebChannel을 등록한 페이지가 외부 문서로 이동하지 않게 한다.
        target = QUrl(url)
        target.setFragment(None)
        return is_main_frame and target == self.entry


class ShellRequests(QWebEngineUrlRequestInterceptor):
    """패키지 자산·썸네일·명시한 개발 서버 외 요청은 차단한다."""

    def __init__(self, root, entry, parent):
        super().__init__(parent)
        self.root, self.entry = root.resolve(), entry

    def interceptRequest(self, info):
        url = info.requestUrl()
        allowed = url.toString() == 'qrc:///qtwebchannel/qwebchannel.js'
        if url.scheme() == 'mvm-thumb':
            allowed = thumbnail_video_id(url.toString()) is not None
        elif url.isLocalFile():
            allowed = Path(url.toLocalFile()).resolve().is_relative_to(self.root)
        elif url.scheme() in ('http', 'https', 'ws', 'wss') and self.entry.scheme() in ('http', 'https'):
            allowed = (url.scheme() in (self.entry.scheme(), 'ws' if self.entry.scheme() == 'http' else 'wss')
                       and url.host() == self.entry.host() and url.port() == self.entry.port())
        info.block(not allowed)


class WebShellHost(QWidget):
    frontend_loaded = Signal()

    def __init__(self, window, *, initial_tab):
        super().__init__(window)
        self.window, self.core = window, window.core
        self.controllers = {}
        self.routes = {}
        self.active_tab = initial_tab
        self._playback_return_tab = initial_tab
        self._active_controller = None
        self._frontend_ready = False
        self._document_loaded = False
        self._load_failed = False
        self._loaded_notified = False
        self._ready_pages = set()
        # 이번 웹 로드에서 한 번 이상 보인 탭. 다시 보일 때는 기본 위치 대신 그 탭에 남은 초점을 되살린다.
        self._shown_tabs = set()
        # 앱 안에서 보이는 내용이 바뀔 때마다 올라가는 번호(#265). 페이지는 이 번호로 다시 보낼지 정한다.
        self.change = 0
        self._pending_focus = None
        # 숨은 뒤 다시 보이면서 초점 요청을 이미 보냈는지. 트레이·긴급 탈출로 다시 보일 때 숨기기 전 초점을 확인할지 정한다.
        self._focus_since_hidden = False
        self._return_generation = 0
        self._return_token = None
        self._return_focus_ready = False
        self._return_frame = None
        self._return_cover = None
        self._return_deadline = QTimer(self)
        self._return_deadline.setSingleShot(True)
        self._return_deadline.timeout.connect(self._return_timeout)
        self.bridge = ShellBridge(self)
        self.highlight_undo = HighlightUndo(self)
        register_thumbnail_scheme()
        use_korean_locale()
        self.view = QWebEngineView(self)
        self.view.setAccessibleName('웹 셸')
        self.setFocusProxy(self.view)
        self.profile = QWebEngineProfile()  # off-the-record 프로필
        self.thumbnails = ThumbnailHandler(self.core, self.profile)
        self.profile.installUrlSchemeHandler(b'mvm-thumb', self.thumbnails)
        dev_url = os.environ.get('MVM_WEB_DEV_URL')
        entry = QUrl(dev_url) if dev_url else QUrl.fromLocalFile(str(Path(__file__).parent / 'web/index.html'))
        if dev_url and not entry.path():
            entry.setPath('/')
        self.requests = ShellRequests(Path(__file__).parent / 'web', entry, self.profile)
        self.profile.setUrlRequestInterceptor(self.requests)
        self.engine_page = ShellWebEnginePage(self.profile, self.view, entry)
        # 재생 대화상자를 오가면 뷰가 호스트의 마지막 자식으로 옮겨진다.
        # 페이지와 프로필을 같은 뷰에 순서대로 두어 항상 페이지부터 파괴한다.
        self.profile.setParent(self.view)
        self.engine_page.setBackgroundColor(QColor(web_tokens()['colors']['background']))
        self.view.setPage(self.engine_page)
        self.channel = QWebChannel(self.engine_page)
        self.channel.registerObject('shell', self.bridge)
        from .web_dialogs_host import WebDialogs
        self.dialogs = WebDialogs(self)
        window.pages.currentChanged.connect(lambda _: self.sync_activation())
        self.channel.registerObject('dialogs', self.dialogs.bridge)
        self.engine_page.setWebChannel(self.channel)
        # file 페이지에서 비-file 썸네일 스킴 접근에 필요하다. 외부 네트워크는 interceptor가 차단한다.
        self.engine_page.settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        self.engine_page.settings().setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanOpenWindows, False)
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.load_error = QLabel('웹 라이브러리를 불러오지 못했습니다. scripts/setup.ps1로 빌드한 뒤 다시 실행하세요.')
        self.load_error.setWordWrap(True)
        self.load_error.hide()
        layout.addWidget(self.load_error)
        layout.addWidget(self.view)
        self.view.loadFinished.connect(self.load_finished)
        self.engine_page.renderProcessTerminated.connect(lambda *_: self.load_finished(False))
        self.view.loadStarted.connect(self.frontend_loading)
        self.entry = entry
        window.settings_menu.aboutToHide.connect(self.settings_closed)
        window.statusBar().messageChanged.connect(self.bridge.shellStatusChanged.emit)
        # 자동 확인·지금 확인의 결과와 알림 선택이 바뀌면 어느 탭에서든 새 버전 알림을 갱신한다.
        window.updates.changed.connect(self.update_changed)
        # 내려받기 진행률은 설정을 읽지 않는 작은 값만 따로 보낸다(약 100ms마다).
        window.updates.install.progressed.connect(self.update_progressed)

    def update_changed(self):
        try:
            self.bridge.shellUpdateChanged.emit(encode(shell_update_data(self.window.updates)))
        except (OSError, sqlite3.Error):
            pass  # 설정을 읽지 못하면 이전 알림을 둔다. 다음 변경이나 새로 연 화면에서 다시 읽는다.

    def update_progressed(self):
        self.bridge.shellUpdateInstallChanged.emit(encode(update_install_data(self.window.updates.install)))

    def content_changed(self, source=None):
        """라이브러리·시청 기록·태그·자막처럼 여러 탭이 보이는 내용이 바뀌었다(#265).

        지금 받지 않은 페이지는 다시 보일 때 한 번 갱신한다. source는 이 변경을 이미 웹에 보낸 페이지다.
        """
        previous, self.change = self.change, self.change + 1
        if source is not None and source.synced_change == previous:
            source.synced_change = self.change

    def noteless_highlight_changed(self):
        self.content_changed(self.controllers['search'])
        controller = self.controllers[self.active_tab]
        if controller.is_active():
            controller.reshown()

    def register_page(self, controller):
        self._register_route(controller.tab, controller)
        self.controllers[controller.tab] = controller
        if controller.bridge is not None:
            self.channel.registerObject(controller.tab, controller.bridge)

    def _register_route(self, tab, route):
        if tab in self.routes:
            raise ValueError(f'중복 웹 탭: {tab}')
        self.routes[tab] = route

    def start(self):
        tab_names = {name for name, _ in TABS}
        if len(tab_names) != len(TABS):
            raise ValueError('TABS에 중복 웹 탭이 있습니다.')
        if set(self.routes) != tab_names:
            raise ValueError('TABS와 페이지 등록부가 일치하지 않습니다.')
        if self.active_tab not in self.controllers:
            raise ValueError('첫 탭은 웹 페이지여야 합니다.')
        if set(self.channel.registeredObjects()) != {contract.name for contract in CONTRACTS}:
            raise ValueError('브리지 계약과 채널 등록부가 일치하지 않습니다.')
        self._pending_focus = self.controllers[self.active_tab].default_focus
        self._shown_tabs = {self.active_tab}
        self.update_entry()
        self.view.load(self.entry)

    def update_entry(self):
        """웹이 처음 그리기 전에 읽을 시작 상태(ShellEntryData)를 문서를 만들 때 넣는다(#267).

        시작 탭과 페이지가 내는 진입 데이터(라이브러리의 저장된 보기 조건 등)다. 웹은 첫 데이터가 오기 전에 이것으로
        자리 표시를 그리고, 숨은 탭의 첫 데이터 요청을 시작 탭 뒤로 미룬다. 다음에 읽는 문서부터 적용된다.
        """
        pages = {tab: data for tab, controller in self.controllers.items() if (data := controller.entry_data()) is not None}
        source = f"window.mvmEntry = {encode({'tab': self.active_tab, 'pages': pages})}"
        scripts = self.engine_page.scripts()
        if any(script.sourceCode() == source for script in scripts.find('mvm-entry')):
            return
        for script in scripts.find('mvm-entry'):
            scripts.remove(script)
        script = QWebEngineScript()
        script.setName('mvm-entry')
        script.setSourceCode(source)
        script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
        script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
        script.setRunsOnSubFrames(False)
        scripts.insert(script)

    def set_tab(self, tab):
        if tab not in self.routes:
            raise ValueError(f'없는 웹 탭: {tab}')
        self.active_tab = tab
        self.sync_activation()
        self.bridge.shellChanged.emit(encode({'tab': tab}))

    def sync_activation(self):
        controller = self.controllers.get(self.active_tab) if self.isVisible() else None
        if controller is self._active_controller:
            return
        previous, self._active_controller = self._active_controller, controller
        if previous is not None:
            previous.deactivated()
        if controller is not None:
            controller.activated()

    def reshow_active(self):
        """트레이에서 다시 연 창처럼 탭 이동 없이 웹이 다시 보일 때. 바뀐 것만 보낸다.

        재생 화면이 덮고 있으면(재생 중 긴급 탈출 복귀) 재생 복귀가 갱신하므로 지금은 만들지 않는다.
        """
        controller = self.controllers.get(self.active_tab)
        if controller is not None and self.isVisible():
            controller.reshown()
            # 숨기기 전 초점이 아직 보이면 그대로 두고, 숨는 동안 사라졌거나 숨었으면 그 탭의 규칙대로 옮긴다(#264).
            # 다시 보이면서 이미 보낸 초점 요청(재생 중 닫을 때 정한 탭의 기본 위치 등)이 있으면 그것이 먼저고,
            # 웹 대화상자가 열려 있으면 초점은 그 대화상자의 것이라 보내지 않는다.
            if not self._focus_since_hidden and self._pending_focus is None and not self.dialogs.blocks_shell_actions:
                self.request_focus('resume')

    def remember_playback_tab(self):
        self._playback_return_tab = self.active_tab

    def return_from_playback(self):
        self.show_page(self._playback_return_tab, returning=True)

    @property
    def return_pending(self):
        return self._return_token is not None

    def cancel_return(self):
        self._return_deadline.stop()
        self.cancel_return_helpers()
        self._return_generation += 1
        self._return_token = None
        self.window.playback_page.setEnabled(True)
        self.window.pages.layout().setStackingMode(QStackedLayout.StackingMode.StackOne)
        if self.window.pages.currentWidget() is self:
            self.window.playback_page.hide()
        self.window.player_shutdown.release()

    def cancel_return_helpers(self):
        # 완료/삭제 예약된 객체를 host가 붙잡지 않게 참조부터 비운다.
        frame, self._return_frame = self._return_frame, None
        cover, self._return_cover = self._return_cover, None
        for helper in (frame, cover):
            if helper is not None:
                try:
                    helper.cancel()
                except RuntimeError:
                    # Qt 부모/renderer 해제로 이미 삭제된 helper도 정리된 상태다.
                    pass

    def show_page(self, tab, *, returning=False):
        """웹을 보이는 크기로 먼저 그린다. 준비 응답까지 이전 재생 표면이 앞을 덮는다."""
        cover = self.window.isVisible() and (self.return_pending or
                    self.window.pages.currentWidget() is self.window.playback_page)
        self._return_generation += 1
        self._return_token = self._return_generation if cover else None
        self._return_focus_ready = False
        self.cancel_return_helpers()
        if cover:
            self._return_deadline.start(_RETURN_TIMEOUT_MS)
        try:
            self.window.end_playback()
            self.window.set_playback_fullscreen(False)
            self.window.playback_page.close_help()
            self.set_tab(tab)
            self.dialogs.restore_page()
            if cover:
                # 현재 페이지를 바꾸면서 native mpv 자식을 숨겼다가 보이면
                # 일시정지된 마지막 프레임도 지워진다. 준비 동안 두 페이지를
                # 모두 표시하고 기존 재생 페이지를 위에 둔다.
                self.window.pages.layout().setStackingMode(QStackedLayout.StackingMode.StackAll)
            if cover:
                # 준비 중 currentWidget을 웹으로 바꾸면 QStackedLayout이 웹을
                # 먼저 올린다. 재생 화면을 다시 올려도 그 사이 present는 되돌릴 수 없다.
                self.window.playback_page.setEnabled(False)
            else:
                self.window.pages.setCurrentWidget(self)
            route = self.routes[tab]
            if returning:
                route.return_from_playback()
            else:
                # 숨어 있던 동안 바뀐 것이 없으면 보내지 않는다. 웹은 숨긴 페이지의 상태를 그대로 갖고 있다.
                route.reshown()
                self.request_focus('restore' if tab in self._shown_tabs else route.default_focus)
            self._shown_tabs.add(tab)
            self._return_focus_ready = True
            self.apply_pending_focus()
            self.prepare_return()
        except Exception:
            self.fail_return(self._return_token)
            raise

    def prepare_return(self):
        controller = self.controllers.get(self.active_tab)
        ready = controller is None or controller.bridge is None or self.active_tab in self._ready_pages
        if (self.return_pending and self._return_focus_ready and self._frontend_ready
                and ready):
            self.bridge.shellPrepareReturn.emit(self._return_token)

    def _return_timeout(self):
        # Windows에서 최대화된 창으로 웹 뷰를 옮기면 Chromium이 가려진 화면을 초당 한 번만 그리기도 한다.
        # 웹이 응답했으면 첫 화면과 그 화면의 합성까지 한 주기를 더 허용한다.
        # 3초 직전에 그림을 받아도 합성 중인 덮개를 먼저 걷으면 목록이 한 프레임 비게 된다.
        presenting = self._return_frame is not None or self._return_cover is not None
        if (presenting and self._return_deadline.interval() == _RETURN_TIMEOUT_MS
                and QApplication.platformName() == 'windows' and self.window.isMaximized()):
            self._return_deadline.start(_THROTTLED_FRAME_MS)
            return
        self.fail_return(self._return_token)

    def fail_return(self, token):
        if token is not None and token == self._return_token:
            self.window.pages.setCurrentWidget(self)
            self.cancel_return()

    def finish_return(self, token):
        # 새 재생·탭 이동·창 닫기 뒤 도착한 웹 응답은 현재 화면을 덮지 않는다.
        if token != self._return_token or not self.return_pending:
            return
        try:
            if self._return_cover is not None:
                self._return_cover.frame_ready()
                return
            if self._return_frame is not None:
                return
            renderers = self.view.findChildren(QQuickWidget)
            if renderers:
                # reparent 직후 rAF가 끝나도 Chromium 텍스처가 아직 없는
                # cleared FBO가 올 수 있다. 실제 내용을 받은 paint까지 기다린다.
                def completed(image):
                    if self._return_frame is frame:
                        self._return_frame = None
                    self.present_return(token, image)
                frame = WebReturnFrame(self, renderers[0], completed)
                self._return_frame = frame
                frame.check()
            else:
                self.present_return(token)
        except Exception:
            self.fail_return(token)
            raise

    def current_frame(self):
        """지금 화면에 그려진 웹 셸 그림. 아직 내용 없는 표면이면 None(지난 화면 저장용, #518)."""
        renderers = self.view.findChildren(QQuickWidget)
        image = renderers[0].grabFramebuffer() if renderers else self.view.grab().toImage()
        return image if has_frame_content(image) else None

    def present_return(self, token, image=None):
        if token != self._return_token or not self.return_pending:
            return
        if (isinstance(image, QImage) and not image.isNull() and self.window.isVisible()
                and QApplication.platformName() == 'windows'):
            def completed():
                if self._return_cover is cover:
                    self._return_cover = None
                    self.fail_return(self._return_token)
            cover = WebReturnCover(self, image, lambda: self.commit_return(token), completed)
            self._return_cover = cover
            cover.start()
        else:
            self.commit_return(token)
            self.fail_return(token)

    def commit_return(self, token):
        if token != self._return_token or not self.return_pending:
            return
        self.window.pages.setCurrentWidget(self)
        self.window.pages.layout().setStackingMode(QStackedLayout.StackingMode.StackOne)
        self.window.playback_page.hide()
        self.window.playback_page.setEnabled(True)
        self.window.player_shutdown.release()
        # native mpv와 웹을 함께 보이는 중간 상태로 flush하지 않는다.
        # StackOne과 표면 숨김을 끝낸 완성된 주 창을 한 번에 그린다.
        self.window.repaint()
        if self._return_cover is not None:
            # 교체 전 rAF 응답과 교체 후 응답을 구분한다. 이전 응답이 중복 도착해도
            # 새 native 표면의 첫 프레임을 기다리는 raster를 먼저 걷지 않는다.
            self._return_generation += 1
            self._return_token = self._return_generation
            self.prepare_return()

    def close_return_tab(self):
        """재생 중 창을 닫아 트레이로 숨길 때 둘 탭. 출발한 페이지가 원하면 그 탭, 아니면 라이브러리."""
        tab = self._playback_return_tab
        return tab if self.controllers[tab].keeps_tab_after_close else 'library'

    def navigate(self, tab):
        self.show_page(tab)

    def handle_key(self, event):
        return False  # 예약 키는 창, 나머지는 Chromium/React가 처리한다.

    def open_key_guide(self):
        """F1 예약 키. 키 안내 창은 웹이 띄우고 내용은 keyGuide 슬롯에서 읽는다."""
        self.bridge.shellKeyGuideRequested.emit(self.active_tab)

    def focus_content(self):
        controller = self.controllers.get(self.active_tab)
        self.request_focus(controller.default_focus if controller else 'shell')

    def request_focus(self, target):
        self._pending_focus = target
        self.apply_pending_focus()

    def apply_pending_focus(self):
        if self.return_pending and not self._return_focus_ready:
            return
        controller = self.controllers.get(self.active_tab)
        ready = controller is None or controller.bridge is None or self.active_tab in self._ready_pages
        if self._frontend_ready and ready and self._pending_focus and self.isVisible():
            target, self._pending_focus = self._pending_focus, None
            self._focus_since_hidden = True
            # 'resume'은 웹 안의 초점만 확인한다. Qt 초점은 트레이 복귀가 숨기기 전 위젯으로 되돌린다.
            if target != 'resume':
                self.view.setFocus()
            if controller and controller.focus_requested is not None:
                controller.focus_requested.emit(target)
            else:
                self.bridge.shellFocusRequested.emit('shell')

    def frontend_loading(self):
        self.cancel_return_helpers()
        if self.return_pending:
            self._return_generation += 1
            self._return_token = self._return_generation
        self._frontend_ready = False
        self._document_loaded = False
        self._load_failed = False
        self._loaded_notified = False
        self._ready_pages.clear()
        # 새로 읽은 웹은 이전 상태를 모르므로 모든 페이지를 다시 보낼 대상으로 둔다.
        self._shown_tabs = {self.active_tab}
        for page in self.controllers.values():
            page.synced_change = None
        controller = self.controllers.get(self.active_tab)
        self._pending_focus = self._pending_focus or (controller.default_focus if controller else 'shell')
        # 다시 읽는 웹(렌더러 재시작 등)은 지금 탭과 보기 조건으로 처음 그린다.
        self.update_entry()

    def load_finished(self, ok):
        self._document_loaded = bool(ok)
        self._load_failed = not ok
        self.load_error.setVisible(not ok)
        if not ok:
            self._frontend_ready = False
            if self.return_pending:
                self.fail_return(self._return_token)
            self.dialogs.abort_on_load_failure()
        else:
            self.dialogs.sync_container()

    def frontend_ready(self):
        self._frontend_ready = True
        self.apply_pending_focus()
        self.notify_loaded()
        self.dialogs.sync_container()

    def page_ready(self, tab):
        self._ready_pages.add(tab)
        # 숨은 탭은 첫 화면 뒤에 준비된다(#267). 지금 탭이 아니면 초점·재생 복귀·첫 진입 알림과 상관없으므로
        # 그 준비가 재생 복귀 준비 신호를 다시 보내지 않게 한다.
        if tab == self.active_tab:
            self.apply_pending_focus()
            self.notify_loaded()

    def notify_loaded(self):
        self.prepare_return()
        controller = self.controllers.get(self.active_tab)
        if (not self._loaded_notified and self._frontend_ready
                and (controller is None or controller.bridge is None or self.active_tab in self._ready_pages)):
            self._loaded_notified = True
            self.frontend_loaded.emit()

    def showEvent(self, event):
        super().showEvent(event)
        self.sync_activation()
        controller = self.controllers.get(self.active_tab)
        if controller:
            controller.refresh_details()
        self.apply_pending_focus()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._focus_since_hidden = False
        self.sync_activation()

    def settings_closed(self):
        if self.window.pages.currentWidget() is self:
            from PySide6.QtCore import QTimer
            QTimer.singleShot(0, self.focus_content)

    def settings_menu_point(self, rect=None):
        """설정 메뉴를 열 전역 좌표. rect는 웹 설정 탭의 CSS 좌표이고 없으면 창 우측 위를 쓴다."""
        window, menu = self.window, self.window.settings_menu
        if self.isVisible() and rect:
            zoom = self.view.zoomFactor()
            return self.view.mapToGlobal(QPoint(round(rect[0] * zoom) - menu.sizeHint().width(), round(rect[1] * zoom)))
        return window.mapToGlobal(QPoint(window.width() - menu.sizeHint().width() - 16, 12))

    def close_popups(self):
        """긴급 탈출: 웹 선택 목록·우클릭 메뉴·자동 완성 목록을 숨기기 전에 닫는다.

        창이 초점을 잃을 때와 같은 blur를 보낸다. 목록은 고르던 항목을 확정하지 않고 닫히며
        웹 대화상자와 입력 내용은 그대로다. 실창의 blur가 늦게 와도 결과가 같다.
        """
        self.engine_page.runJavaScript(
            "document.activeElement?.dispatchEvent(new FocusEvent('focusout', {bubbles: true}));"
            " window.dispatchEvent(new Event('blur'))")

    def popup_settings_menu(self):
        """웹 설정 탭의 실제 CSS 좌표를 Qt 전역 좌표로 바꾼다. 숨은 웹은 창 우측 위를 쓴다."""
        window = self.window
        menu = window.settings_menu

        def popup(rect=None):
            from shiboken6 import isValid
            if not isValid(self) or not isValid(window) or not window.isActiveWindow():
                return
            menu.popup(self.settings_menu_point(json.loads(rect) if rect else None))

        if self.isVisible() and self._frontend_ready:
            self.engine_page.runJavaScript("""JSON.stringify((() => {
              const tab = document.querySelector('nav [data-tab="settings"]');
              if (!tab) return null;
              const rect = tab.getBoundingClientRect(); return [rect.right, rect.bottom];
            })())""", popup)
        else:
            popup()
