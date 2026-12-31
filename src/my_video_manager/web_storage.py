"""설정 안의 저장 공간 정리 작업 수명. 디스크 집계와 정리는 UI 스레드 밖에서 직렬 실행한다."""
import sqlite3

from PySide6.QtCore import QObject, Qt, QThread

from .web_json import encode
from .web_storage_data import (
    empty_categories_data,
    parse_storage_categories_json,
    storage_result_data,
    storage_summary_categories_data,
)

_SELF_CLEANUP_BLOCKER = '저장 공간 정리가 진행 중입니다.'
_STORAGE_ERRORS = (ValueError, OSError, sqlite3.Error, RuntimeError)
_UNEXPECTED_ERROR_MESSAGE = '저장 공간 작업이 예상하지 못한 오류로 끝났습니다.'


class StorageWorker(QThread):
    def __init__(self, operation, parent):
        super().__init__(parent)
        self.operation = operation
        self.result = None
        self.error = _UNEXPECTED_ERROR_MESSAGE

    def run(self):
        try:
            self.result = self.operation()
        except _STORAGE_ERRORS as error:
            self.error = str(error)
        else:
            self.error = ''


class StorageControls(QObject):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.core = page.core
        self.worker = None
        self.busy = False
        self.operation = ''
        self._generation = 0
        self._pending_refresh = False
        self.state = dict(
            loaded=False,
            busy=False,
            operation='',
            lockReason=self.lock_reason(),
            totalBytes=0,
            categories=empty_categories_data(),
            lastResult=None,
            warning='',
            error='',
        )

    @property
    def cleaning(self) -> bool:
        return self.busy and self.operation == 'clean'

    def lock_reason(self) -> str:
        if self.page.library.worker is not None:
            return (
                '중복 정리가 진행 중입니다. 정리가 끝난 뒤 다시 시도하세요.'
                if self.page.library.cleaning
                else '폴더 검사가 진행 중입니다. 검사가 끝난 뒤 정리하세요.'
            )
        if hasattr(self.page, 'backups') and self.page.backups.busy:
            return '백업 작업이 진행 중입니다. 백업이 끝난 뒤 정리하세요.'
        blocker = self.core.storage_cleanup_blocker()
        if blocker and not (self.cleaning and blocker == _SELF_CLEANUP_BLOCKER):
            return blocker
        return ''

    def _stamp(self) -> str:
        self._generation += 1
        return encode({**self.state, 'generation': self._generation})

    def snapshot(self) -> str:
        self.state['lockReason'] = self.lock_reason()
        return self._stamp()

    def emit(self) -> None:
        self.state['busy'] = self.busy
        self.state['operation'] = self.operation
        self.state['lockReason'] = self.lock_reason()
        self.page.bridge.storageChanged.emit(self._stamp())

    def sync_lock_reason(self) -> None:
        reason = self.lock_reason()
        if reason != self.state['lockReason']:
            self.emit()

    def _start_worker(self, operation) -> None:
        self.worker = StorageWorker(operation, self)
        self.worker.finished.connect(self.completed, Qt.ConnectionType.QueuedConnection)
        self.worker.start()

    def refresh(self) -> str:
        if self.busy:
            if self.operation == 'clean':
                self._pending_refresh = True
                return encode({'ok': True})
            self.emit()
            return encode({'ok': True})
        self.busy = True
        self.operation = 'refresh'
        self.state['error'] = ''
        self.emit()
        self._start_worker(self.core.storage_cleanup_summary)
        return encode({'ok': True})

    def clean(self, categories_json: str) -> str:
        try:
            categories = parse_storage_categories_json(categories_json)
        except ValueError as error:
            return encode({'error': str(error)})
        if self.busy:
            return encode({'error': '진행 중인 저장 공간 작업이 끝난 뒤 다시 시도하세요.'})
        if reason := self.lock_reason():
            return encode({'error': reason})
        self.busy = True
        self.operation = 'clean'
        self.state['error'] = ''
        self.state['lastResult'] = None
        self.emit()

        def run():
            result = None
            clean_error = ''
            try:
                result = self.core.clean_storage(categories)
            except _STORAGE_ERRORS as error:
                clean_error = str(error)
            summary = None
            refresh_error = ''
            try:
                summary = self.core.storage_cleanup_summary()
            except _STORAGE_ERRORS as error:
                refresh_error = str(error)
            return result, clean_error, summary, refresh_error

        self._start_worker(run)
        return encode({'ok': True})

    def completed(self) -> None:
        worker, self.worker = self.worker, None
        if worker is None:
            return
        try:
            from shiboken6 import isValid
            if not isValid(self) or not isValid(self.page):
                return
            operation = self.operation
            finished = False
            try:
                if operation == 'refresh':
                    if worker.error:
                        self.state['error'] = worker.error
                    else:
                        summary = worker.result
                        self.state.update(
                            loaded=True,
                            totalBytes=summary.total_bytes,
                            categories=storage_summary_categories_data(summary),
                            warning=summary.scene_index_warning,
                            error='',
                        )
                elif operation == 'clean':
                    if worker.error:
                        self.state['error'] = worker.error
                        self.page.library.refresh(preserve_selection=True)
                    else:
                        result, clean_error, summary, refresh_error = worker.result
                        if result is not None:
                            self.state['lastResult'] = storage_result_data(result)
                        if summary is not None:
                            self.state.update(
                                loaded=True,
                                totalBytes=summary.total_bytes,
                                categories=storage_summary_categories_data(summary),
                                warning=summary.scene_index_warning,
                            )
                        if clean_error and refresh_error:
                            self.state['error'] = f'{clean_error} (용량을 다시 계산하지 못했습니다: {refresh_error})'
                        elif clean_error:
                            self.state['error'] = clean_error
                        elif refresh_error:
                            self.state['error'] = f'정리는 완료했지만 용량을 다시 계산하지 못했습니다: {refresh_error}'
                        else:
                            self.state['error'] = ''
                        self.page.library.refresh(preserve_selection=True)
                finished = True
            except _STORAGE_ERRORS as error:
                self.state['error'] = str(error)
                finished = True
            finally:
                if not finished and not self.state['error']:
                    self.state['error'] = _UNEXPECTED_ERROR_MESSAGE
                self.busy = False
                self.operation = ''
                self.emit()
                if self._pending_refresh:
                    self._pending_refresh = False
                    self.refresh()
        finally:
            worker.deleteLater()

    def wait_for_worker(self) -> None:
        if self.worker is not None and self.worker.isRunning():
            self.worker.wait()
