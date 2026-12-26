"""번역 작업자·대기열과 웹 CLI 선택·재시도 진입. 정책은 AppCore에 둔다."""

from threading import Event

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot

from .core import CommandType
from .key_display import display_keys
from .translation import TranslationCancelled
from .translation_source import ONSCREEN, TRANSCRIPT


class TranslationWorker(QThread):
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, core, parent):
        super().__init__(parent)
        self.core = core

    def run(self):
        try:
            self.completed.emit(self.core.process_next_translation())
        except Exception as error:
            self.failed.emit(str(error))


class ApiCheckWorker(QThread):
    """범용 API 연결 확인 한 번. done(ConnectionCheck 또는 None, 오류 문구)은 화면 스레드에서 부르고,
    취소한 뒤에는 이미 도착한 결과도 버린다."""
    _checked = Signal(object, str)

    def __init__(self, core, parent, base_url, api_key, done):
        super().__init__(parent)
        self.core, self.base_url, self.api_key, self.done = core, base_url, api_key, done
        self.cancellation = Event()
        self._checked.connect(self._deliver)

    def run(self):
        try:
            result, error = self.core.check_translation_api(
                base_url=self.base_url, api_key=self.api_key, cancellation=self.cancellation), ''
        except TranslationCancelled:
            return
        except Exception as failure:
            result, error = None, str(failure) or type(failure).__name__
        self._checked.emit(result, error)

    @Slot(object, str)
    def _deliver(self, result, error):
        if not self.cancellation.is_set():
            self.done(result, error)

    def cancel(self):
        self.cancellation.set()


class TranslationControls(QObject):
    video_changed = Signal(int)

    def __init__(self, window):
        super().__init__(window)
        self.window, self.core = window, window.core
        self.worker = None
        self.api_checks = set()  # 취소했지만 아직 끝나지 않은 확인도 있다.
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.process_queue)
        self.timer.start(500)

    def settings(self):
        self.window.web_host.dialogs.run('translation')

    def check_api(self, done, *, base_url=None, api_key='') -> ApiCheckWorker:
        """범용 API 연결 확인을 뒤에서 시작한다. 결과가 필요 없어지면 돌려준 확인을 cancel()한다."""
        check = ApiCheckWorker(self.core, self, base_url, api_key, done)
        self.api_checks.add(check)
        check.finished.connect(self.api_check_finished)
        check.start()
        return check

    @Slot()
    def api_check_finished(self):
        check = self.sender()
        self.api_checks.discard(check)
        check.deleteLater()

    def process_queue(self):
        if self.worker or not self.core.translation_ready():
            return
        self.worker = TranslationWorker(self.core, self)
        self.worker.completed.connect(self.completed)
        self.worker.failed.connect(lambda error: self.window.statusBar().showMessage(f"번역 처리 실패: {error}"))
        self.worker.finished.connect(self.finished)
        self.window.statusBar().showMessage("한국어 자막 처리 중입니다. 원어 자막은 지금 볼 수 있습니다…")
        self.worker.start()

    def completed(self, result):
        if result is None:
            return
        task = self.core.subtitle_task(result.video_id, source=result.source)
        bar = self.window.statusBar()
        bar.setToolTip(result.error_detail or "")
        if result.state == "held":
            bar.showMessage(f"{task.label} 보류 · {result.retry_at.astimezone():%H:%M} 자동 재시도 · {result.error}")
        elif result.error:
            bar.showMessage(f"{task.label} 실패 · {result.error} 번역 방식 / 재시도에서 다시 요청하세요.")
        else:
            keys = next((display_keys(row.keys) for row in self.core.key_bindings()
                         if row.command.kind == CommandType.TOGGLE_SUBTITLE_LANGUAGE), "키 미할당")
            bar.showMessage(f"{task.label} {'완료' if result.state == 'completed' else '진행'} · "
                            f"{result.completed_lines}/{result.total_lines}줄" +
                            ('' if result.source == ONSCREEN else f' · 원어/{task.short_label} 전환: {keys}'))
            session = self.core.playback.session
            if (result.source == TRANSCRIPT and result.state == "completed" and self.window.player
                    and session and session.video_id == result.video_id):
                try:
                    self.window.player.set_subtitle(self.core.playback_subtitle(result.video_id))
                except Exception as error:
                    bar.showMessage(f"{task.subtitle_label}은 저장됐지만 표시에 실패했습니다: {error}")
        self.video_changed.emit(result.video_id)

    def toggle(self) -> bool:
        """원어/번역 자막을 바꾼다. 바꿀 수 없으면 이유를 안내하고 False를 돌려준다."""
        changed, message = self.core.toggle_subtitle_language()
        if not changed:
            self.window.statusBar().showMessage(message, 4000)
            return False
        self.window.player.set_subtitle(self.core.playback_subtitle(self.core.playback.session.video_id))
        return True

    def finished(self):
        self.worker.deleteLater()
        self.worker = None

    def shutdown(self):
        self.timer.stop()
        self.core.stop_translation_processing()
        for check in self.api_checks:
            check.cancel()
        for check in self.api_checks:
            check.wait()
        if self.worker:
            self.worker.wait()
