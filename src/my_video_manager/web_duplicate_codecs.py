from threading import Event, Thread

from PySide6.QtCore import QObject, Qt, Signal

from .web_duplicates_data import codec_data
from .web_json import encode


class CodecReader(QObject):
    _read = Signal(object, object)

    def __init__(self, core, published, parent):
        super().__init__(parent)
        self.core, self.published = core, published
        self.video_id = self.cancellation = None
        self._read.connect(self._publish, Qt.ConnectionType.QueuedConnection)

    def start(self, video_id):
        self.stop()
        cancellation = Event()
        readings = self.core.read_duplicate_codecs(video_id, cancellation=cancellation)
        self.video_id, self.cancellation = video_id, cancellation
        # 끊긴 네트워크 드라이브의 파일 확인은 취소할 수 없다. 앱 종료가 그것을 기다리지 않게 데몬 스레드에서 읽는다.
        Thread(target=self._run, args=(readings, cancellation), name='duplicate-codecs', daemon=True).start()

    def _run(self, readings, cancellation):
        try:
            for reading in readings:
                self._read.emit(cancellation, reading)
        except RuntimeError:
            # 앱이 끝나며 이 객체가 먼저 지워졌으면 받을 곳이 없다.
            if not cancellation.is_set():
                raise

    def _publish(self, cancellation, reading):
        if cancellation is self.cancellation and not cancellation.is_set():
            self.published.emit(encode(codec_data(self.video_id, reading)))

    def pause(self):
        if self.cancellation is not None:
            self.cancellation.set()

    def resume(self):
        if self.video_id is not None:
            try:
                self.start(self.video_id)
            except ValueError:
                pass

    def stop(self):
        self.pause()
        self.video_id = self.cancellation = None
