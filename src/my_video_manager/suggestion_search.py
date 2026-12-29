"""비슷한 영상·유사 중복 찾기를 화면 스레드가 아닌 곳에서 한 번 돌린다. 제안 창과 라이브러리 배너, 중복 정리가 함께 쓴다."""
from threading import Event

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal, Slot


class SuggestionSearch(QObject):
    """찾기 한 번. 화면 스레드에 살며 작업자의 진행·결과를 받아 receiver에 넘긴다. 취소한 뒤에 온 결과는 버린다.
    parent가 소유해 작업자 스레드에서 지워지지 않는다."""
    progress_reported = Signal(int, int)
    finished = Signal(object, str)

    def __init__(self, parent, receiver, calculate):
        """calculate(progress=..., cancelled=...)를 작업자에서 부르고, 끝나면 receiver.completed(결과, 오류 문구)를 부른다.
        receiver에 progressed(끝낸 수, 전체)도 있어야 한다."""
        super().__init__(parent)
        self.receiver = receiver
        self.stop = Event()
        self.progress_reported.connect(self._progressed)
        self.finished.connect(self._finished)
        QThreadPool.globalInstance().start(_Calculation(self, calculate))

    def cancel(self):
        self.stop.set()

    @Slot(int, int)
    def _progressed(self, done, total):
        if not self.stop.is_set():
            self.receiver.progressed(done, total)

    @Slot(object, str)
    def _finished(self, result, message):
        if not self.stop.is_set():
            self.receiver.completed(result, message)
        self.deleteLater()


class _Calculation(QRunnable):
    def __init__(self, search, calculate):
        super().__init__()
        self.search, self.calculate = search, calculate

    def run(self):
        search = self.search
        try:
            result = self.calculate(progress=self.progress, cancelled=search.stop.is_set)
        except Exception as error:
            result, message = None, str(error) or type(error).__name__
        else:
            message = ''
        try:
            search.finished.emit(result, message)
        except RuntimeError:
            # 종료는 DB를 닫기 전에 이 계산이 끝나기를 기다린다(MainWindow.wait_for_database_workers).
            # 그 사이 받을 객체가 먼저 지워졌으면 결과를 버린다.
            pass

    def progress(self, done, total):
        try:
            self.search.progress_reported.emit(done, total)
        except RuntimeError:
            pass
