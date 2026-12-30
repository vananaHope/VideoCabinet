"""라이브러리 작업과 검사 수명주기 연결."""
import logging
from dataclasses import dataclass, replace

from PySide6.QtCore import QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import QFileDialog, QMessageBox

from .duplicates import CleanupFailure, CleanupResult
from .library import ScanIssue
from .near_duplicate_cleanup import DiscardResult, DiscardState, NearCleanupResult
from .web_dialogs_entries import TagEditor, TagManager, TagSuggestions


@dataclass(frozen=True)
class ScanReport:
    """검사 안내. message는 진행·요약·실패 문구, issues는 마지막 검사가 남긴 안내다.

    finished는 끝난 검사의 결과(작업 결과)라 닫을 수 있다는 뜻이다. 처음 설명과 검사 중 문구는 현재 상태라 닫지 않는다.
    닫은 묶음(dismissed)은 보고와 함께 다니므로, 조용한 검사가 이전 안내를 되돌려도 닫힌 채 남고 새 결과는 다시 보인다.
    """
    message: str
    failed: bool = False
    issues: tuple[ScanIssue, ...] = ()
    finished: bool = False
    dismissed: frozenset[str] = frozenset()

    def dismiss(self, group):
        return replace(self, dismissed=self.dismissed | {group})


@dataclass(frozen=True)
class CleanupReport:
    result: CleanupResult | None = None
    error: str = ""

    @property
    def message(self):
        if self.result is None:
            return f"복사본을 옮기지 않았습니다: {self.error}"
        failed = f" · {len(self.result.failures)}개는 옮기지 못했습니다" if self.result.failures else ""
        unrecorded = (f" · {len(self.result.unrecorded)}개는 라이브러리에 기록하지 못했습니다"
                      if self.result.unrecorded else "")
        return f"복사본 {len(self.result.moved)}개를 휴지통으로 옮겼습니다{failed}{unrecorded}"

    @property
    def moved(self):
        return len(self.result.moved) if self.result else 0

    @property
    def moved_bytes(self):
        return self.result.moved_bytes if self.result else 0

    @property
    def failures(self) -> tuple[CleanupFailure, ...]:
        return (*self.result.failures, *self.result.unrecorded) if self.result else ()

    @property
    def discards(self) -> tuple[DiscardResult, ...]:
        return ()


@dataclass(frozen=True)
class NearCleanupReport:
    result: NearCleanupResult | None = None
    error: str = ""

    @property
    def message(self):
        if self.result is None:
            return f"유사 영상을 정리하지 않았습니다: {self.error}"
        merged = [discard for discard in self.discards if discard.state == DiscardState.MERGED]
        unmerged = len(self.discards) - len(merged)
        if merged:
            differing = sum(bool(discard.changes) for discard in merged)
            different = f" · {differing}편은 확인한 것과 다르게 합쳤습니다" if differing else ""
            left = f" · {unmerged}편은 합치지 않았습니다" if unmerged else ""
            return f"유사 영상 {len(merged)}편을 원본에 합치고 파일 {self.moved}개를 휴지통으로 옮겼습니다{different}{left}"
        moved = f" · 파일 {self.moved}개는 휴지통으로 옮겼습니다" if self.moved else ""
        return f"유사 영상 {unmerged}편을 합치지 않았습니다{moved}"

    @property
    def moved(self):
        return sum(len(discard.files.moved) for discard in self.result.discards) if self.result else 0

    @property
    def moved_bytes(self):
        return sum(discard.files.moved_bytes for discard in self.result.discards) if self.result else 0

    @property
    def failures(self) -> tuple[CleanupFailure, ...]:
        return ()

    @property
    def discards(self) -> tuple[DiscardResult, ...]:
        return self.result.discards if self.result else ()


SCAN_RUNNING_MESSAGE = "영상을 검사하고 썸네일을 만드는 중입니다…"
# 조용한 시작 검사가 끝난 뒤 복원할지 판단하는 기준 안내.
SCAN_RUNNING = ScanReport(SCAN_RUNNING_MESSAGE)


class ScanWorker(QThread):
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, core, parent, operation=None):
        super().__init__(parent)
        self.operation = operation or core.scan

    def run(self):
        try:
            self.completed.emit(self.operation())
        except Exception as error:
            logging.getLogger(__name__).exception('라이브러리 작업 실패')
            self.failed.emit(str(error))


class LibraryOperations:
    """웹 라이브러리의 업무 대화상자와 검사 수명주기."""

    def edit_video_tags(self):
        if (video_id := self.selected_video_id()) is not None:
            TagEditor(self.core, video_id=video_id, parent=self).exec()
            self.refresh()

    def manage_tags(self):
        TagManager(self.core, self).exec()
        self.refresh()

    def suggest_similar(self, tag_id):
        TagSuggestions(self.core, tag_id, self).exec()
        self.refresh()

    def request_subtitles(self):
        self.window.subtitles.request()

    def show_review(self):
        self.window.show_review()
        self.refresh_details()

    def add_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "감시 폴더 선택")
        if folder:
            try:
                self.core.add_watched_folder(folder)
                self.refreshed.emit()
                if self.worker is None:
                    self.scan()
                else:
                    # 폴더 선택 중 시작된 검사는 새 폴더를 모르므로 끝난 뒤 다시 검사한다.
                    self.window.folder_watch.request_full_scan()
            except (OSError, ValueError) as error:
                QMessageBox.warning(self, "감시 폴더", str(error))

    def scan(self, checked=False, *, operation=None, quiet_if_unchanged=False, known_issues=()):
        if self.worker is not None:
            if operation is not None:
                # 대화상자에서 고른 작업은 안내 대신 예외로 올려 각 화면의 오류 자리에 보여 준다.
                raise ValueError("진행 중인 검사가 끝난 뒤 다시 시도하세요.")
            return
        self._quiet_scan = quiet_if_unchanged
        # 조용한 검사에서 이미 알린 안내만 다시 나오면 새 안내가 없는 것으로 본다.
        self._known_issues = known_issues
        if quiet_if_unchanged:
            self._previous_scan_report = self.window.web_host.controllers['folders'].report
        self.start_worker(operation, self.scan_completed,
                          lambda error: self.report_scan(ScanReport(f"검사 실패: {error}", failed=True, finished=True)))
        self.report_scan(SCAN_RUNNING)
        self.worker.start()

    def start_worker(self, operation, completed, failed):
        self.worker = ScanWorker(self.core, self, operation)
        self.worker.completed.connect(completed)
        self.worker.failed.connect(failed)
        self.worker.finished.connect(self.scan_finished)
        self.scan_state_changed.emit(True)
        self.publish_library(preserve_selection=True)

    def clean_duplicates(self, request):
        self._clean(lambda: self.core.clean_duplicates(request), CleanupReport, "복사본을 휴지통으로 옮기는 중입니다…")

    def clean_near_duplicates(self, request):
        self._clean(lambda: self.core.clean_near_duplicates(request), NearCleanupReport, "유사 영상을 정리하는 중입니다…")

    def _clean(self, operation, report, running_message):
        if self.worker is not None:
            raise ValueError("진행 중인 검사가 끝난 뒤 다시 시도하세요.")
        self.cleaning = True
        self.start_worker(operation, lambda result: self.cleanup_completed(report(result)),
                          lambda error: self.cleanup_completed(report(error=error)))
        self._show_cleanup_status(running_message)
        self.worker.start()

    def cleanup_completed(self, report):
        self.refresh(preserve_selection=True)
        self.cleaned.emit(report)
        self._show_cleanup_status(report.message)

    def _show_cleanup_status(self, text):
        shown_on_page = self.window.web_host.active_tab == 'folders'
        self.window.show_status("" if shown_on_page else text)

    def open_folder(self, path):
        """폴더를 Windows 탐색기에서 연다. 열지 못하면 화면의 오류 자리에 보이도록 예외로 올린다."""
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(path))):
            raise OSError(f"폴더를 열지 못했습니다. 폴더가 옮겨졌거나 드라이브가 연결되지 않았는지 확인하세요: {path}")

    def copy_folder_location(self, path):
        QGuiApplication.clipboard().setText(str(path))
        self.window.show_status(f"위치를 복사했습니다: {path}")

    def rescan_folder(self, path):
        """그 폴더와 하위 폴더만 다시 검사한다. 전체 검사와 같은 작업자·안내 경로라 화면이 멈추지 않고, 검사 중이면 거절한다."""
        self.scan(operation=lambda: self.core.scan(folders=(path,)))

    def report_scan(self, report):
        self.window.show_status(report.message)
        self.scan_message.emit(report)

    def scan_completed(self, result):
        self.refresh(preserve_selection=True)
        if self._quiet_scan and result.added == 0 and all(i in self._known_issues for i in result.issues):
            # 검사 중 다른 안내가 들어왔으면 그것을 덮어쓰지 않는다.
            if self.window.web_host.controllers['folders'].report == SCAN_RUNNING:
                self.scan_message.emit(self._previous_scan_report)
                self.window.show_status("")
            return
        summary = f"영상 {result.added}개 등록 · 전체 {len(self.cards)}개"
        self.scan_message.emit(ScanReport(summary, issues=result.issues, finished=True))
        self.window.show_status(f"{summary} · 안내 {len(result.issues)}개")

    def scan_finished(self):
        self.worker.deleteLater()
        self.worker, self.cleaning = None, False
        self.scan_state_changed.emit(False)
        self.publish_library(preserve_selection=True)

    def show_series(self):
        video_id = self.selected_video_id()
        series = next((s for s in self.snapshot.series if video_id in s.video_ids), None)
        self.window.web_host.dialogs.run('series', series_id=series.id if series else None)
        self.refresh()

    def show_status(self, text):
        self.window.show_status(text)
