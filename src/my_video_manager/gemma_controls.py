"""Gemma 로컬의 모델·실행 파일 받기와 지우기를 앱 수명에 연결한다. 무엇을 할지는 GemmaTranslation이 정한다."""
from dataclasses import dataclass, field, replace
from functools import partial
import logging
import threading
import time

from PySide6.QtCore import QObject, Qt, Signal

from .cuda_runtime import PreparationCancellation
from .llama_server import AUTO_BACKEND, LlamaServerStopped

log = logging.getLogger(__name__)
PROGRESS_SECONDS = 0.1
SHUTDOWN_WAIT_SECONDS = 1.0


@dataclass(frozen=True)
class GemmaTask:
    """진행 중인 작업의 표시 값. 스냅샷이라 바뀌면 changed가 다시 온다."""

    action: str  # install, remove-model, remove-runtime
    received: int = 0
    total: int = 0
    phase: str = ''  # download, verify, extract. 받기 시작하기 전에는 비어 있다.
    cancellation: PreparationCancellation = field(default_factory=PreparationCancellation, compare=False, repr=False)


@dataclass(frozen=True)
class GemmaOutcome:
    action: str
    cancelled: bool
    error: str


class _Signals(QObject):
    progressed = Signal(object, object)  # 작업의 cancellation(어느 작업인지), 바뀐 값
    finished = Signal(str)
    detected = Signal()


class GemmaControls(QObject):
    """한 번에 한 작업만 데몬 스레드에서 돌린다. 창을 닫아도 이어지고, 앱을 끝내면 취소한다."""

    changed = Signal()

    def __init__(self, window):
        super().__init__(window)
        self.gemma = window.core.gemma
        self.task: GemmaTask | None = None
        self.outcome: GemmaOutcome | None = None
        self._threads = set()
        self._detecting = False
        self._closed = threading.Event()
        # 작업자가 늦게 끝나도 지워진 객체로 보내지 않게 신호는 부모 없는 객체가 따로 쥔다.
        self._signals = _Signals()
        self._signals.progressed.connect(self._progressed, Qt.ConnectionType.QueuedConnection)
        self._signals.finished.connect(self._finished, Qt.ConnectionType.QueuedConnection)
        self._signals.detected.connect(self._detected, Qt.ConnectionType.QueuedConnection)

    def detect(self) -> None:
        """이 PC의 장치를 뒤에서 확인한다. 이미 확인했으면 아무것도 하지 않는다."""
        if self._detecting or self._closed.is_set() or self.gemma.snapshot()['detected']:
            return
        self._detecting = True

        def work():
            try:
                self.gemma.detect_device(self._closed)
            except LlamaServerStopped:
                pass
            except Exception as error:
                log.warning('Gemma 로컬에 쓸 장치를 확인하지 못했습니다: %s', error)
            self._emit(self._signals.detected)

        self._run('gemma-detect', work)

    def install(self, model: str, device: str) -> bool:
        """아직 없는 파일만 받는다. 모델이 로컬 파일이면 실행 파일만 받는다. 다른 작업이 돌고 있으면 False다."""
        return self._start(GemmaTask('install'), partial(self._install, state=self.gemma.snapshot(), model=model, device=device))

    def remove_model(self, model: str) -> bool:
        return self._start(GemmaTask('remove-model'), lambda task: self.gemma.remove_model(model))

    def remove_runtime(self, backend: str) -> bool:
        return self._start(GemmaTask('remove-runtime'), lambda task: self.gemma.remove_runtime(backend))

    def cancel(self) -> None:
        if self.task:
            self.task.cancellation.set()
            self.changed.emit()

    def forget_outcome(self) -> None:
        self.outcome = None

    def _start(self, task: GemmaTask, work) -> bool:
        if self.task or self._closed.is_set():
            return False
        self.task, self.outcome = task, None

        def run():
            error = ''
            try:
                work(task)
            except LlamaServerStopped:
                error = '취소했습니다.'
            except Exception as failure:
                error = str(failure)
                if not task.cancellation.is_set():
                    log.warning('Gemma 로컬 작업 실패 action=%s: %s %s', task.action, error,
                                getattr(failure, 'detail', ''))
            self._emit(self._signals.finished, error)

        self._run(f'gemma-{task.action}', run)
        self.changed.emit()
        return True

    def _install(self, task: GemmaTask, *, state: dict, model: str, device: str) -> None:
        # 설정 DB는 화면 스레드에서만 읽는다. 앱이 끝나는 동안 작업자가 DB를 다시 열지 않는다.
        backend = self.gemma.detect_device(task.cancellation) if device == AUTO_BACKEND else device
        steps = [(install, name, item['size']) for install, name, key, items in (
            (self.gemma.install_runtime, backend, 'backend', state['runtimes']),
            (self.gemma.install_model, model, 'id', state['presets']))
            for item in items if item[key] == name and not item['installed']]
        total, done, shown = sum(size for *_, size in steps), 0, 0.0

        def progress(value):
            nonlocal shown
            now = time.monotonic()
            if now - shown >= PROGRESS_SECONDS:
                shown = now
                self._emit(self._signals.progressed, task.cancellation,
                           dict(received=done + value.overall_completed, total=total, phase=value.phase))

        for install, name, size in steps:
            install(name, cancellation=task.cancellation, progress=progress)
            done += size

    def _run(self, name, work):
        def run():
            try:
                work()
            finally:
                self._threads.discard(thread)

        thread = threading.Thread(target=run, name=name, daemon=True)
        self._threads.add(thread)
        thread.start()

    def _emit(self, signal, *values):
        if self._closed.is_set():
            return
        try:
            signal.emit(*values)
        except RuntimeError:
            pass  # 종료 중 Qt 객체가 먼저 지워졌다.

    def _progressed(self, cancellation, changes):
        if self.task and self.task.cancellation is cancellation:
            self.task = replace(self.task, **changes)
            self.changed.emit()

    def _finished(self, error):
        if self._closed.is_set():
            return
        task, self.task = self.task, None
        self.outcome = GemmaOutcome(task.action, bool(error) and task.cancellation.is_set(), error)
        self.changed.emit()

    def _detected(self):
        self._detecting = False
        self.changed.emit()

    def shutdown(self) -> None:
        """새 작업을 막고 진행 중인 작업을 취소한다. 기다리지 않는다."""
        self._closed.set()
        if self.task:
            self.task.cancellation.interrupt()

    def wait_for_workers(self) -> None:
        """받던 파일을 지울 시간을 잠깐 준다. 못 지운 것은 다음에 받을 때 지운다."""
        self.shutdown()
        deadline = time.monotonic() + SHUTDOWN_WAIT_SECONDS
        for thread in tuple(self._threads):
            thread.join(max(0, deadline - time.monotonic()))
