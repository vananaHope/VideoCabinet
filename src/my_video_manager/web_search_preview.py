from PySide6.QtCore import QEvent, QObject, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QWidget

POLL_MS = 30
FAILED = '미리보기 실패: '
CLOSED_BEFORE_OPENING = '하이라이트를 저장하지 못했습니다: 영상이 열리기 전에 미리보기가 닫혔습니다.'


class PreviewPopup(QObject):
    run_closed = Signal(int)
    highlight_ready = Signal(object)

    def __init__(self, page):
        super().__init__(page)
        self.page, self.host, self.window, self.core = page, page.host, page.window, page.core
        self.run, self.key, self.plan = 0, '', None
        self.opened = self.highlight_waiting = False
        self.player, self.surface = None, None
        self.timer = QTimer(self)
        self.timer.setInterval(POLL_MS)
        self.timer.timeout.connect(self.follow)
        self.window.installEventFilter(self)

    def start(self, run, result, css_box):
        self.stop()
        if not (self.page.is_active() and self.window.isActiveWindow()):
            self.run_closed.emit(run)
            return
        plan = self.core.search_preview(result)
        path = self.core.playback_location(result.video_id).path
        subtitle = self.core.preview_subtitle(result.video_id)
        if self.window.player is not None:
            self.window.player.pause()
        self.show_surface(css_box)
        self.run, self.key, self.plan = run, result.key, plan
        self.opened = self.highlight_waiting = False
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

    def show_surface(self, css_box):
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
            self.player.measures_start = False
            self.surface = surface
        self.place(css_box)
        self.surface.show()
        self.surface.raise_()

    def place(self, css_box):
        if self.surface is not None:
            zoom = self.host.view.zoomFactor()
            self.surface.setGeometry(QRect(*(round(value * zoom) for value in css_box)) & self.host.rect())

    def highlight(self):
        if self.plan is not None:
            self.highlight_waiting = True
            self.follow()

    def follow(self):
        failure = self.advance()
        if failure is not None:
            self.highlight_waiting = False
            self.stop()
            self.report(failure)
        elif self.opened and self.highlight_waiting:
            self.highlight_waiting = False
            self.highlight_ready.emit(self.plan)

    def advance(self):
        try:
            unopened = self.player.take_current_file_failure()
            if unopened is not None:
                return f'영상을 열지 못했습니다 · {unopened}'
            self.repeat_span()
        except Exception as error:
            return str(error)

    def report(self, failure):
        self.window.statusBar().showMessage(f'{FAILED}{failure}')

    def repeat_span(self):
        positions = self.player.take_positions()
        self.opened = self.opened or bool(positions)
        ended = any(position >= self.plan.end for position, _ in positions)
        if self.player.take_eof() or ended:
            self.player.seek_to(self.plan.start, resume=True)

    def stop(self):
        if self.highlight_waiting:
            self.follow()
        if self.plan is None:
            return
        if self.highlight_waiting:
            self.highlight_waiting = False
            self.window.statusBar().showMessage(CLOSED_BEFORE_OPENING, 5000)
        self.timer.stop()
        self.key, self.plan = '', None
        self.surface.hide()
        try:
            self.player.stop()
        except Exception as error:
            self.retire_engine()
            self.report(error)
        self.run_closed.emit(self.run)

    def release(self):
        self.stop()
        if self.player is not None:
            self.retire_engine()

    def retire_engine(self):
        player, surface, self.player, self.surface = self.player, self.surface, None, None
        player.prepare_close()
        self.window.player_shutdown.retire(player, surface)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.WindowDeactivate:
            self.stop()
        return super().eventFilter(watched, event)
