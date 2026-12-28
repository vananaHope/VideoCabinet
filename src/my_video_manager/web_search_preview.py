"""검색 미리보기 팝업. 메인 플레이어와 따로 만든 보조 엔진으로 한 구간만 되풀이한다."""
from PySide6.QtCore import QEvent, QObject, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QWidget

POLL_MS = 30


class PreviewPopup(QObject):
    """보조 엔진과 그 표면을 가진다. 위치 보고는 되풀이에만 쓰고 재생 세션이나 시청 기록에 넘기지 않는다."""
    # 닫힌 미리보기의 번호. 웹은 이미 끝난 미리보기의 닫힘을 새로 누른 것과 가려 듣는다.
    closed = Signal(int)

    def __init__(self, page):
        super().__init__(page)
        self.host, self.window, self.core = page.host, page.window, page.core
        self.run, self.key, self.plan = 0, '', None
        self.player, self.surface = None, None
        self.timer = QTimer(self)
        self.timer.setInterval(POLL_MS)
        self.timer.timeout.connect(self.follow)
        self.window.installEventFilter(self)

    def start(self, run, result, box):
        self.stop()
        if not self.window.isActiveWindow():
            self.closed.emit(run)
            return
        plan = self.core.search_preview(result)
        path = self.core.playback_location(result.video_id).path
        subtitle = self.core.preview_subtitle(result.video_id)
        if self.window.player is not None:
            self.window.player.pause()
        self.show_surface(box)
        self.run, self.key, self.plan = run, result.key, plan
        try:
            player = self.player
            self.window.apply_audio(player)
            player.apply_playback_options((1.0, self.subtitles_shown()))
            player.prefer_audio_track(self.core.audio_track_chooser(result.video_id))
            player.set_subtitle_delay(self.core.subtitle_delay(result.video_id))
            player.play(path, plan.start, subtitle=subtitle)
        except Exception:
            self.stop()
            raise
        self.timer.start()

    def subtitles_shown(self):
        return self.window.player.playback_options()[1] if self.window.player is not None else True

    def show_surface(self, box):
        if self.player is None:
            surface = QWidget(self.host)
            surface.setObjectName('search-preview')
            surface.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
            surface.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors)
            surface.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            palette = surface.palette()
            palette.setColor(QPalette.ColorRole.Window, QColor(Qt.GlobalColor.black))
            surface.setPalette(palette)
            surface.setAutoFillBackground(True)
            try:
                self.player = self.window.player_factory(int(surface.winId()))
            except Exception:
                surface.deleteLater()
                raise
            # 재생 시작 시간 기록은 사용자가 재생한 영상의 것이다.
            self.player.measures_start = False
            self.surface = surface
        self.place(box)
        self.surface.show()
        self.surface.raise_()

    def place(self, box):
        """box는 웹 셸의 CSS 좌표다. 셸 밖으로 나간 부분은 자른다."""
        if self.surface is not None:
            zoom = self.host.view.zoomFactor()
            self.surface.setGeometry(QRect(*(round(value * zoom) for value in box)) & self.host.rect())

    def follow(self):
        ended = any(position >= self.plan.end for position, _ in self.player.take_positions())
        if self.player.take_eof() or ended:
            self.player.seek_to(self.plan.start, resume=True)

    def stop(self):
        """팝업을 닫고 파일을 내린다. 엔진은 탭에 머무는 동안 다음 미리보기에 다시 쓴다."""
        if self.plan is None:
            return
        self.timer.stop()
        self.key, self.plan = '', None
        self.surface.hide()
        self.player.stop()
        self.closed.emit(self.run)

    def release(self):
        """엔진까지 해제한다. 검색 탭을 떠나거나 창을 숨기거나 끝낼 때 부른다."""
        self.stop()
        if self.player is not None:
            player, surface, self.player, self.surface = self.player, self.surface, None, None
            player.prepare_close()
            self.window.player_shutdown.retire(player, surface)

    def eventFilter(self, watched, event):
        # 창이 비활성이 되면 웹이 Space를 뗀 것을 듣지 못한다.
        if event.type() == QEvent.Type.WindowDeactivate:
            self.stop()
        return super().eventFilter(watched, event)
